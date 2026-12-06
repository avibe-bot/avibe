import inspect
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path


import pytest

from tests.fixtures.control_files import complete, publish
from tests.fixtures.device_test_helpers import owned_process_group, reap_child, register_owned_process

pytestmark = pytest.mark.reap_processes

REPO_ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = REPO_ROOT / "scripts" / "docker-entrypoint.sh"

STAND_IN_PYTHON = """\
#!/usr/bin/env python3
import os
import re
import sys
import time
import json
from pathlib import Path

# PUBLISH_FUNCTION
args = sys.argv[1:]
ctl = Path(os.environ["CTL"])
runtime = Path(os.environ["AVIBE_HOME"]) / "runtime"
runtime.mkdir(parents=True, exist_ok=True)


def held_until(name):
    # Held until the test releases it with a file: a gate the test controls, never a sleep standing in for an order.
    while not (ctl / name).exists():
        time.sleep(0.01)


if args and args[0] == "main.py":
    publish(ctl / "service.pid", str(os.getpid()))
    if os.environ.get("SERVICE_GATE"):
        held_until("service-may-exit")
    sys.exit(int(os.environ.get("SERVICE_EXIT", "42")))

if args[:2] == ["-m", "vibe.log_sink"]:
    sys.stdin.buffer.read()
    sys.exit(0)

if args[:1] == ["-"] and len(args) > 1:
    try:
        print(json.loads(Path(args[1]).read_text(encoding="utf-8")).get("state") or "")
    except Exception:
        sys.exit(1)
    sys.exit(0)

if len(args) >= 2 and args[0] == "-c":
    code = args[1]
    if "get_runtime_dir" in code:
        print(runtime)
    elif "run_ui_server" in code:
        publish(ctl / "ui.pid", str(os.getpid()))
        if os.environ.get("UI_GATE"):
            held_until("ui-may-exit")
            try:
                (ctl / "ui-may-exit").unlink()
                sys.exit(int(os.environ.get("UI_EXIT", "1")))
            except FileNotFoundError:
                pass
        time.sleep(30)
    elif "write_status" in code:
        line = " ".join(code.split())
        state = re.search(r"write_status\\('([a-z]+)'", code)
        if state:
            publish(runtime / "status.json", json.dumps({"state": state.group(1)}))
        with (ctl / "status-calls.log").open("a", encoding="utf-8") as calls:
            calls.write(line + "\\n")
        if "'ui restarted after crash'" in line:
            publish(ctl / "ui-restarted-status", line)
        if "'running', 'started'" in code and os.environ.get("HOLD_START_UNTIL"):
            held_until(os.environ["HOLD_START_UNTIL"])
        if os.environ.get("FAIL_STATUS") and os.environ["FAIL_STATUS"] in code:
            sys.exit(1)  # a status that cannot be written
sys.exit(0)
"""

# `sleep` is how the supervisor loop paces itself (one second per pass); the shim records it once the sleep finishes.
SLEEP_SHIM = """\
#!/bin/bash
"$REAL_SLEEP" "$@" || exit $?
echo "$*" >> "$CTL/sleep.log"
"""

# `tr` is the first thing a pass runs (it reads the pid file): armed, the next pass stops there, inside
# ensure_service_pid, until the test releases it.
TR_SHIM = """\
#!/bin/bash
if [ -e "$CTL/hold-next-pass" ] && mv "$CTL/hold-next-pass" "$CTL/pass-held" 2>/dev/null; then
    while [ ! -e "$CTL/pass-release" ]; do "$REAL_SLEEP" 0.01; done
fi
exec "$REAL_TR" "$@"
"""


class Stage:
    """The entry script, run as it ships in full mode, with stand-ins whose every move the test releases by file."""

    def __init__(self, case, **env):
        self.case = case
        tmp = Path(tempfile.mkdtemp())
        case.addCleanup(shutil.rmtree, tmp, True)
        self.ctl = tmp / "ctl"
        self.ctl.mkdir()
        self.runtime = tmp / "home" / "runtime"
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        publisher = "import os\nfrom pathlib import Path\n\n\n" + inspect.getsource(publish)
        stand_in = STAND_IN_PYTHON.replace("# PUBLISH_FUNCTION\n", publisher)
        for name, body in (("python", stand_in), ("sleep", SLEEP_SHIM), ("tr", TR_SHIM)):
            (bin_dir / name).write_text(body, encoding="utf-8")
            (bin_dir / name).chmod(0o755)
        self.stderr = self.ctl / "stderr.log"
        self.extra = []
        self.env = {
            **os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "CTL": str(self.ctl),
            "AVIBE_HOME": str(tmp / "home"), "REAL_SLEEP": shutil.which("sleep"), "REAL_TR": shutil.which("tr"),
            **env,
        }
        self.proc = None
        case.addCleanup(self.close)

    def start(self):
        self.stderr_file = self.stderr.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            ["bash", str(ENTRYPOINT), "full"], cwd=REPO_ROOT, env=self.env, stdout=subprocess.DEVNULL,
            stderr=self.stderr_file, start_new_session=True)
        register_owned_process(self.proc, founded_group=True)

    def close(self):
        if self.proc is not None:
            reap_child(self.proc, close_stdin=False, grace=0.0, kill_wait=15.0, founded_group=True)
            self.stderr_file.close()
        for process in self.extra:
            reap_child(process, close_stdin=False, grace=0.0, kill_wait=15.0, founded_group=True)

    def until(self, what, condition, seconds=60):
        """Polls for an event that will happen, and fails with the script's stderr if it does not."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.case.fail(f"never happened: {what}\n{self.stderr.read_text(encoding='utf-8')}")

    def release(self, name):
        (self.ctl / name).write_text("", encoding="utf-8")

    def has(self, name):
        return (self.ctl / name).exists()

    def service_pid(self):
        path = self.ctl / "service.pid"
        self.until("the service started", lambda: complete(path) is not None)
        return int(complete(path))

    def ui_pid(self):
        path = self.ctl / "ui.pid"
        self.until("the UI started", lambda: complete(path) is not None)
        return int(complete(path))

    def status_calls(self):
        path = self.ctl / "status-calls.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def passes(self):
        """Loop passes that have completed: each ends with `sleep 1`."""
        path = self.ctl / "sleep.log"
        return path.read_text(encoding="utf-8").split().count("1") if path.exists() else 0

    def until_dead(self, pid):
        def dead():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
            return not state.strip() or state.strip().startswith("Z")

        self.until(f"process {pid} was dead", dead)

    def replacement(self):
        """A process of its own, named in the pid file as the service that replaced the old one."""
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        register_owned_process(process, founded_group=True)
        self.extra.append(process)
        self.runtime.mkdir(parents=True, exist_ok=True)
        publish(self.runtime / "vibe.pid", str(process.pid))
        return process.pid

    def log(self):
        return self.stderr.read_text(encoding="utf-8")


class DockerEntrypointSupervisorTests(unittest.TestCase):
    def test_a_control_file_is_read_only_once_it_is_whole(self):
        """The reader never takes "exists" for "ready": a created-but-empty or unterminated file is not there yet."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "service.pid"
            self.assertIsNone(complete(path))  # missing
            path.write_text("", encoding="utf-8")  # created, not yet written: what `write_text` and `>` leave first
            self.assertTrue(path.exists())
            self.assertIsNone(complete(path))
            path.write_text("123", encoding="utf-8")  # partly written
            self.assertIsNone(complete(path))
            path.write_text("123\n", encoding="utf-8")
            self.assertEqual(complete(path), "123\n")
            other = Path(tmpdir) / "other.pid"
            publish(other, "456")
            self.assertEqual(complete(other), "456\n")
            self.assertEqual([p.name for p in Path(tmpdir).glob("*.partial")], [])  # nothing is left half-written

    def test_ui_process_uses_bounded_log_sinks(self):
        entrypoint = ENTRYPOINT.read_text(encoding="utf-8")

        self.assertIn('python -m vibe.log_sink "$ui_stdout"', entrypoint)
        self.assertIn('python -m vibe.log_sink "$ui_stderr"', entrypoint)
        subprocess.run(["bash", "-n", str(ENTRYPOINT)], check=True)

    def test_first_start_seeds_the_shared_first_run_config(self):
        """A container without a config starts from the first run every other entry point seeds.

        This runs the entrypoint's seeding step with the real interpreter. The
        stubbed `python` in the tests below answers every `-c` snippet with exit
        0, which is how a snippet importing a name that no longer existed went
        unnoticed.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            shim = bin_dir / "python"
            shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            shim.chmod(shim.stat().st_mode | stat.S_IEXEC)

            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
            env["HOME"] = str(tmp_path / "user")
            env["AVIBE_HOME"] = str(tmp_path / "avibe")

            result = subprocess.run(
                ["bash", str(ENTRYPOINT), "exec", "true"],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            config = json.loads((tmp_path / "avibe" / "config" / "config.json").read_text(encoding="utf-8"))
            self.assertIs(config["setup_completed"], False)
            self.assertEqual(config["platform"], "avibe")
            self.assertEqual(config["platforms"], {"enabled": [], "primary": "avibe"})

    def test_full_mode_exits_when_service_process_dies(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            fake_python = tmp_path / "python"
            fake_python.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/env python3
                    import os
                    import sys
                    import time
                    from pathlib import Path

                    args = sys.argv[1:]
                    if args and args[0] == "main.py":
                        sys.exit(42)

                    if len(args) >= 2 and args[:2] == ["-m", "vibe.log_sink"]:
                        sys.stdin.buffer.read()
                        sys.exit(0)

                    if len(args) >= 2 and args[0] == "-c":
                        code = args[1]
                        if "get_runtime_dir" in code:
                            print(Path(os.environ["AVIBE_HOME"]) / "runtime")
                            sys.exit(0)
                        if "run_ui_server" in code:
                            time.sleep(30)
                        sys.exit(0)

                    sys.exit(0)
                    """
                ),
                encoding="utf-8",
            )
            fake_python.chmod(fake_python.stat().st_mode | stat.S_IEXEC)

            env = os.environ.copy()
            env["PATH"] = f"{tmp_path}{os.pathsep}{env.get('PATH', '')}"
            env["AVIBE_HOME"] = str(tmp_path / "home")

            with owned_process_group(
                ["bash", str(ENTRYPOINT), "full"],
                cwd=REPO_ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                close_stdin=False,
                grace=0.0,
            ) as proc:
                stdout, stderr = proc.communicate(timeout=10)

            self.assertEqual(proc.returncode, 42, stdout + stderr)
            self.assertIn("Service exited unexpectedly", stderr)

    def test_the_service_that_died_before_the_first_pass_gives_its_own_exit_code(self):
        # The start-up status call is held until the service is dead, so the loop's first pass comes after it.
        stage = Stage(self, SERVICE_GATE="1", HOLD_START_UNTIL="service-gone")
        stage.start()
        pid = stage.service_pid()
        stage.release("service-may-exit")
        stage.until_dead(pid)
        stage.release("service-gone")
        self.assertEqual(stage.proc.wait(timeout=60), 42, stage.log())
        self.assertIn("Service exited unexpectedly (code: 42)", stage.log())

    def test_the_service_that_died_during_a_pass_gives_its_own_exit_code(self):
        # The first pass is held inside ensure_service_pid, where the old script had already forked the
        # substitution that could not see the status; the service dies while it is held.
        stage = Stage(self, SERVICE_GATE="1")
        stage.release("hold-next-pass")
        stage.start()
        pid = stage.service_pid()
        stage.until("the pass was held", lambda: stage.has("pass-held"))
        stage.release("service-may-exit")
        stage.until_dead(pid)
        stage.release("pass-release")
        self.assertEqual(stage.proc.wait(timeout=60), 42, stage.log())
        self.assertIn("Service exited unexpectedly (code: 42)", stage.log())

    def test_full_mode_uses_avibe_home_for_runtime_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            fake_python = tmp_path / "python"
            fake_python.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/env python3
                    import os
                    import sys
                    import time
                    from pathlib import Path

                    args = sys.argv[1:]
                    avibe_runtime_dir = Path(os.environ["AVIBE_HOME"]) / "runtime"

                    if args and args[0] == "main.py":
                        time.sleep(30)
                        sys.exit(0)

                    if len(args) >= 2 and args[0] == "-c":
                        code = args[1]
                        if "get_runtime_dir" in code:
                            print(avibe_runtime_dir)
                            sys.exit(0)
                        if "run_ui_server" in code:
                            time.sleep(30)
                            sys.exit(0)
                        if "write_status" in code:
                            avibe_runtime_dir.mkdir(parents=True, exist_ok=True)
                            (avibe_runtime_dir / "status.json").write_text("{}", encoding="utf-8")
                            sys.exit(0)
                        if "stop_service" in code or "ensure_data_dirs" in code:
                            sys.exit(0)
                    sys.exit(0)
                    """
                ),
                encoding="utf-8",
            )
            fake_python.chmod(fake_python.stat().st_mode | stat.S_IEXEC)

            env = os.environ.copy()
            env["PATH"] = f"{tmp_path}{os.pathsep}{env.get('PATH', '')}"
            env["AVIBE_HOME"] = str(tmp_path / "avibe-home")
            env["VIBE_REMOTE_HOME"] = str(tmp_path / "legacy-home")

            with owned_process_group(
                ["bash", str(ENTRYPOINT), "full"],
                cwd=REPO_ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                close_stdin=False,
                grace=5.0,
                kill_wait=5.0,
            ):
                runtime_pid_path = Path(env["AVIBE_HOME"]) / "runtime" / "vibe.pid"
                for _ in range(50):
                    if runtime_pid_path.exists():
                        break
                    time.sleep(0.1)
                self.assertTrue(runtime_pid_path.exists())
                legacy_pid_path = Path(env["VIBE_REMOTE_HOME"]) / "runtime" / "vibe.pid"
                self.assertFalse(legacy_pid_path.exists())

    def _replacement_is_adopted(self, stage, replacement_pid):
        stage.until("the replacement was recorded in the status",
                    lambda: f"'service restarted in container', {replacement_pid}," in stage.status_calls())
        self.assertIn(f"Detected replacement service PID {replacement_pid}, continuing supervisor loop.", stage.log())
        self.assertNotIn("Service exited unexpectedly", stage.log())

    def test_a_replacement_written_after_the_old_service_died_is_adopted(self):
        stage = Stage(self, SERVICE_GATE="1")
        stage.start()
        pid = stage.service_pid()
        stage.until("the supervisor started", lambda: "'running', 'started'" in stage.status_calls())
        stage.release("service-may-exit")
        stage.until_dead(pid)
        replacement = stage.replacement()
        self._replacement_is_adopted(stage, replacement)
        self.assertIsNone(stage.proc.poll())

    def test_a_replacement_written_before_the_old_service_died_is_adopted_the_same_way(self):
        stage = Stage(self, SERVICE_GATE="1")
        stage.start()
        pid = stage.service_pid()
        stage.until("the supervisor started", lambda: "'running', 'started'" in stage.status_calls())
        replacement = stage.replacement()
        self._replacement_is_adopted(stage, replacement)
        # The old service now dies: it is no longer the one tracked, so the supervisor must carry on.
        stage.release("service-may-exit")
        stage.until_dead(pid)
        seen = stage.passes()
        stage.until("two more passes after the death", lambda: stage.passes() >= seen + 2)
        self.assertIsNone(stage.proc.poll())
        self.assertNotIn("Service exited unexpectedly", stage.log())

    def test_ui_restart_after_service_replacement_records_the_replacement_pid(self):
        stage = Stage(self, SERVICE_GATE="1", UI_GATE="1")
        stage.start()
        pid = stage.service_pid()
        stage.ui_pid()
        stage.until("the supervisor started", lambda: "'running', 'started'" in stage.status_calls())
        replacement = stage.replacement()
        self._replacement_is_adopted(stage, replacement)
        stage.release("ui-may-exit")
        stage.until(
            "the restarted UI was recorded in the status",
            lambda: complete(stage.ctl / "ui-restarted-status") is not None,
        )
        record = complete(stage.ctl / "ui-restarted-status")
        self.assertIn(f"'running', 'ui restarted after crash', {replacement},", record)
        self.assertNotIn(f"'ui restarted after crash', {pid},", record)
        self.assertIsNone(stage.proc.poll(), stage.log())
        self.assertNotIn("Service exited unexpectedly", stage.log())

    def test_a_status_that_cannot_be_written_does_not_stop_the_container_of_a_replaced_service(self):
        stage = Stage(self, SERVICE_GATE="1", FAIL_STATUS="service restarted in container")
        stage.start()
        pid = stage.service_pid()
        stage.until("the supervisor started", lambda: "'running', 'started'" in stage.status_calls())
        replacement = stage.replacement()
        stage.until("the replacement was adopted (its status write failed)",
                    lambda: f"'service restarted in container', {replacement}," in stage.status_calls())
        # The old service goes; the loop must carry on tracking the replacement.
        stage.release("service-may-exit")
        stage.until_dead(pid)
        seen = stage.passes()
        stage.until("two more passes after the death", lambda: stage.passes() >= seen + 2)
        self.assertIsNone(stage.proc.poll(), stage.log())
        self.assertNotIn("Service exited unexpectedly", stage.log())

    def test_a_status_that_cannot_be_written_does_not_change_the_exit_code(self):
        stage = Stage(self, SERVICE_GATE="1", FAIL_STATUS="service exited unexpectedly")
        stage.start()
        pid = stage.service_pid()
        stage.until("the supervisor started", lambda: "'running', 'started'" in stage.status_calls())
        stage.release("service-may-exit")
        stage.until_dead(pid)
        self.assertEqual(stage.proc.wait(timeout=60), 42, stage.log())  # the service's own, not the writer's 1

    def test_full_mode_keeps_ui_alive_when_service_is_stopped_intentionally(self):
        stage = Stage(self, SERVICE_GATE="1", SERVICE_EXIT="0")
        stage.start()
        pid = stage.service_pid()
        stage.until("the supervisor started", lambda: "'running', 'started'" in stage.status_calls())
        start_status = complete(stage.runtime / "status.json")
        self.assertIsNotNone(start_status)
        self.assertEqual(json.loads(start_status), {"state": "running"})
        # As the stop command leaves it: the status says stopped, then the service goes.
        publish(stage.runtime / "status.json", json.dumps({"state": "stopped"}))
        stage.release("service-may-exit")
        stage.until_dead(pid)
        # Passes that began after the death have completed (a pass that is unsure waits for a replacement first,
        # so this is not instant): had the stop been taken for a crash, the script would have left by now.
        seen = stage.passes()
        stage.until("two more passes after the death", lambda: stage.passes() >= seen + 2)
        self.assertIsNone(stage.proc.poll())
        self.assertNotIn("Service exited unexpectedly", stage.log())


if __name__ == "__main__":
    unittest.main()
