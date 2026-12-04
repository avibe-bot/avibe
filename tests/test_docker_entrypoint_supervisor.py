import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = REPO_ROOT / "scripts" / "docker-entrypoint.sh"


class DockerEntrypointSupervisorTests(unittest.TestCase):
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

            result = subprocess.run(
                ["bash", str(ENTRYPOINT), "full"],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )

            self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
            self.assertIn("Service exited unexpectedly", result.stderr)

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

            proc = subprocess.Popen(
                ["bash", str(ENTRYPOINT), "full"],
                cwd=REPO_ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                runtime_pid_path = Path(env["AVIBE_HOME"]) / "runtime" / "vibe.pid"
                for _ in range(50):
                    if runtime_pid_path.exists():
                        break
                    time.sleep(0.1)
                self.assertTrue(runtime_pid_path.exists())
                legacy_pid_path = Path(env["VIBE_REMOTE_HOME"]) / "runtime" / "vibe.pid"
                self.assertFalse(legacy_pid_path.exists())
            finally:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.communicate(timeout=5)

    def test_full_mode_tracks_restarted_service_pid(self):
        for publication in ("already-published", "during-replacement-wait"):
            with self.subTest(publication=publication), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                runtime = root / "runtime"
                runtime.mkdir()
                # A UI restart publishes the service PID the supervisor actually retained.
                # End the first UI before the first supervision pass, not after a guessed delay.
                python = root / "python"
                python.write_text(
                    textwrap.dedent("""\
                    #!/bin/sh
                    case "$*" in
                        main.py) exec /bin/sleep 30 ;;
                        *get_runtime_dir*) echo "$FIXTURE_RUNTIME" ;;
                        *run_ui_server*) exec /bin/sleep 30 ;;
                        *"'started',"*)
                            ui=$(cat "$FIXTURE_RUNTIME/vibe-ui.pid")
                            # The launcher can still have its inherited TERM trap before exec.
                            kill -KILL "$ui"
                            while kill -0 "$ui" 2>/dev/null; do /bin/sleep 0.01; done
                            if [ "$PUBLICATION" = already-published ]; then
                                echo "$REPLACEMENT" > "$FIXTURE_RUNTIME/vibe.pid"
                            else
                                old=$(cat "$FIXTURE_RUNTIME/vibe.pid")
                                kill -KILL "$old"
                                while kill -0 "$old" 2>/dev/null; do /bin/sleep 0.01; done
                                touch "$FIXTURE_RUNTIME/publish-on-poll"
                            fi ;;
                        *"'ui restarted after crash',"*)
                            printf '%s\\n' "$2" > "$FIXTURE_RUNTIME/status.tmp"
                            mv "$FIXTURE_RUNTIME/status.tmp" "$FIXTURE_RUNTIME/status-call" ;;
                    esac
                    """),
                    encoding="utf-8",
                )
                python.chmod(0o755)
                # In the second case the old PID is dead and its pidfile still unchanged
                # on the first read. Publish on the supervisor's poll, independent of its interval.
                sleeper = root / "sleep"
                sleeper.write_text(
                    textwrap.dedent("""\
                    #!/bin/sh
                    if [ -f "$FIXTURE_RUNTIME/publish-on-poll" ]; then
                        echo "$REPLACEMENT" > "$FIXTURE_RUNTIME/vibe.pid"
                    fi
                    exec /bin/sleep "$@"
                    """),
                    encoding="utf-8",
                )
                sleeper.chmod(0o755)
                with subprocess.Popen(["/bin/sleep", "30"]) as replacement:
                    try:
                        env = dict(
                            os.environ,
                            PATH=f"{root}{os.pathsep}{os.environ['PATH']}",
                            AVIBE_HOME=str(root),
                            FIXTURE_RUNTIME=str(runtime),
                            PUBLICATION=publication,
                            REPLACEMENT=str(replacement.pid),
                        )
                        proc = subprocess.Popen(
                            ["bash", str(ENTRYPOINT), "full"],
                            cwd=root,
                            env=env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE,
                            text=True,
                            start_new_session=True,
                        )
                        try:
                            receipt = runtime / "status-call"
                            deadline = time.monotonic() + 4
                            while not receipt.exists() and proc.poll() is None and time.monotonic() < deadline:
                                time.sleep(0.02)
                            self.assertIsNone(proc.poll())
                            self.assertTrue(receipt.exists(), "Supervisor never published the restarted UI's status")
                            self.assertIn(
                                f"runtime.write_status('running', 'ui restarted after crash', {replacement.pid}, ",
                                receipt.read_text(encoding="utf-8"),
                            )
                        finally:
                            # Include both stand-in children even if the supervisor has already exited.
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            _, stderr = proc.communicate(timeout=5)
                        self.assertNotIn("Service exited unexpectedly", stderr)
                    finally:
                        replacement.kill()

    def test_full_mode_keeps_ui_alive_when_service_is_stopped_intentionally(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            fake_python = tmp_path / "python"
            fake_python.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/env python3
                    import json
                    import os
                    import sys
                    import threading
                    import time
                    from pathlib import Path

                    args = sys.argv[1:]
                    runtime_dir = Path(os.environ["AVIBE_HOME"]) / "runtime"
                    runtime_dir.mkdir(parents=True, exist_ok=True)
                    status_path = runtime_dir / "status.json"

                    if args and args[0] == "main.py":
                        time.sleep(1)
                        sys.exit(0)

                    if args and args[0] == "-":
                        try:
                            payload = json.loads(Path(args[1]).read_text(encoding="utf-8"))
                        except Exception:
                            sys.exit(1)
                        state = payload.get("state")
                        if isinstance(state, str):
                            print(state)
                        sys.exit(0)

                    if len(args) >= 2 and args[0] == "-c":
                        code = args[1]
                        if "get_runtime_dir" in code:
                            print(runtime_dir)
                            sys.exit(0)
                        if "run_ui_server" in code:
                            def stop_service_later():
                                time.sleep(0.5)
                                status_path.write_text(json.dumps({"state": "stopped"}), encoding="utf-8")

                            threading.Thread(target=stop_service_later, daemon=True).start()
                            time.sleep(30)
                            sys.exit(0)
                        if "write_status" in code:
                            state = "running"
                            if "stopping" in code:
                                state = "stopping"
                            elif "stopped" in code:
                                state = "stopped"
                            elif "restarting" in code:
                                state = "restarting"
                            status_path.write_text(json.dumps({"state": state}), encoding="utf-8")
                            sys.exit(0)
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

            proc = subprocess.Popen(
                ["bash", str(ENTRYPOINT), "full"],
                cwd=REPO_ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                time.sleep(4)
                self.assertIsNone(proc.poll())
            finally:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    _stdout, stderr = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    _stdout, stderr = proc.communicate(timeout=5)

            self.assertNotIn("Service exited unexpectedly", stderr)


if __name__ == "__main__":
    unittest.main()
