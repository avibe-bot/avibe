"""Test-owned Python children that signal from inside the intended entry point."""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


# Usable inside a -c program, a checkout main.py or the body of the UI stand-in.
READY_SLEEP = "import os, time; open(os.environ['AVIBE_TEST_CHILD_READY'], 'xb').close(); time.sleep(60)"
SLEEPER_ARGS = ["-c", READY_SLEEP]


@contextmanager
def ready_child(argv, cwd=None):
    with TemporaryDirectory(prefix="avibe-test-child-") as tmp:
        ready = Path(tmp) / "ready"
        proc = subprocess.Popen([sys.executable, *argv], cwd=cwd, env={**os.environ, "AVIBE_TEST_CHILD_READY": str(ready)})
        try:
            deadline = time.monotonic() + 5
            while not ready.exists():
                if proc.poll() is not None:
                    raise AssertionError(f"child pid={proc.pid} exited before signalling readiness: {proc.returncode}")
                if time.monotonic() >= deadline:
                    raise AssertionError(f"child pid={proc.pid} did not signal readiness within 5s")
                time.sleep(0.01)
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
