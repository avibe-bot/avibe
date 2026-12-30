"""What the hermetic app needs on Windows: no process groups there, and a home that Windows programs find. Imported for its effect."""

import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import psutil
import pytest

from tests.e2e.drivers import model_hub_app

KILL = getattr(signal, "SIGKILL", signal.SIGTERM)  # On Windows SIGTERM ends the process at once, without a word to it.


def left_over(marker):
    """The command's own processes that still run."""
    if sys.platform != "win32":
        lines = subprocess.run(["ps", "-eo", "pid,ppid,etime,args"], capture_output=True, text=True).stdout.splitlines()
        return [line[:140] for line in lines if marker in line and "pytest" not in line]
    got = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        line = " ".join(proc.info["cmdline"] or [])
        if marker in line and "pytest" not in line:
            got.append(f"{proc.info['pid']} {line}"[:140])
    return got


@pytest.fixture
def factory(request):
    return windows_app if sys.platform == "win32" else request.getfixturevalue("model_hub_app_factory")


@contextmanager
def windows_app(*, enabled=True, extra_env=None, before_start=None):
    """The factory of tests/e2e/conftest.py, which refuses Windows."""
    root = Path(tempfile.mkdtemp(prefix="avibe-e2e-", dir=os.environ["RUNNER_TEMP"]))
    app = model_hub_app.ModelHubTestApp(Path(__file__).resolve().parents[2], root, enabled=enabled, extra_env=extra_env)
    if before_start is not None:
        before_start(app)
    with app:
        yield app


if sys.platform == "win32":
    for module in list(sys.modules.values()):  # pytest may hold its conftest under another name than an import does.
        if "win32" not in (getattr(module, "_MODEL_HUB_SUPPORTED_PLATFORMS", None) or {"win32"}):
            module._MODEL_HUB_SUPPORTED_PLATFORMS = frozenset({*module._MODEL_HUB_SUPPORTED_PLATFORMS, "win32"})  # Else all is skipped.
    App = model_hub_app.ModelHubTestApp
    plain = App._environment

    def _environment(self, extra_env):
        env = plain(self, extra_env)
        for name in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "PROGRAMFILES", "PROGRAMDATA", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"):
            if name in os.environ:
                env[name] = os.environ[name]
        env["PATH"] = os.pathsep.join((os.path.dirname(sys.executable), os.environ["PATH"]))
        env.update(USERPROFILE=str(self.home), APPDATA=str(self.home / "AppData" / "Roaming"), LOCALAPPDATA=str(self.home / "AppData" / "Local"),
                   PYTHONUTF8="1")
        for name in ("APPDATA", "LOCALAPPDATA"):
            os.makedirs(env[name], exist_ok=True)
        return env

    def _stop_process(process):
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(20)

    def _terminate_owned_process_groups(self):
        for _ in range(20):
            found = []
            for proc in psutil.process_iter(["pid", "cmdline", "environ"]):
                try:
                    of_this_home = str(self.avibe_home) in " ".join(proc.info["cmdline"] or []) or (proc.info["environ"] or {}).get("AVIBE_HOME") == str(self.avibe_home)
                    if of_this_home and proc.pid != os.getpid():
                        found.append(proc)
                        proc.kill()
                except psutil.Error:
                    pass
            if not found:
                return
            time.sleep(0.5)

    App._environment = _environment
    App._stop_process = staticmethod(_stop_process)
    App._terminate_owned_process_groups = _terminate_owned_process_groups
    model_hub_app.register_owned_process = lambda *_a, **_k: None
