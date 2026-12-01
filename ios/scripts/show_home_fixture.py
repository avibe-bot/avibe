"""Scoped HTTPS consumer fixture; its certificate is trusted only by its own simulator."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import signal
import selectors
import shutil
import subprocess
import sys
import tempfile
import threading
import time


PREFIX = "AvibeSheetFixtureTests/ShowHomeScreenUITests/"


class FixtureDiagnostics:
    """Passive, capped observation; never changes a fixture operation's result."""

    def __init__(self, source, temp):
        self.source, self.owned, self.temp = source, None, temp
        self.worker = None
        self.samples = 0
        self.list_sampled = False

    def emit(self, **fields):
        try:
            print("Show Home diagnostic " + json.dumps(fields, sort_keys=True), flush=True)
        except Exception:
            pass  # A broken diagnostic sink cannot replace the fixture verdict.

    def probe(self, command):
        # No shell, arguments/env in output, retries, or unbounded pipe reads.
        proc = None
        try:
            deadline = time.monotonic() + 4
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            data = bytearray()
            with selectors.DefaultSelector() as reader:
                reader.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return {"status": "timeout"}
                    if not reader.select(remaining):
                        return {"status": "timeout"}
                    block = os.read(proc.stdout.fileno(), 4096)
                    if not block:
                        code = proc.wait(timeout=max(0.001, deadline - time.monotonic()))
                        return {"status": "ok", "data": bytes(data)} if code == 0 else {"status": "exit", "code": code}
                    data.extend(block)
                    if len(data) > 65536:
                        return {"status": "output_limit"}
        except Exception as error:
            return {"status": type(error).__name__}
        finally:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=1)
                except Exception:
                    pass
                try:
                    if proc.stdout is not None:
                        proc.stdout.close()
                except Exception:
                    pass

    def device_states(self, result):
        if result.get("status") != "ok":
            return {"source": "unknown", "owned": "unknown", "probe": result.get("status")}
        try:
            rows = [row for group in json.loads(result["data"])["devices"].values() for row in group]
            def state(identifier):
                if identifier is None:
                    return "not_created"
                matches = [row for row in rows if row.get("udid") == identifier]
                if not matches:
                    return "absent"
                value = matches[0].get("state")
                return value if value in {"Booted", "Booting", "Shutdown", "Shutting Down"} else "unknown"
            return {"source": state(self.source), "owned": state(self.owned),
                    "booted_count": sum(row.get("state") == "Booted" for row in rows)}
        except Exception:
            return {"source": "unknown", "owned": "unknown", "probe": "invalid_response"}

    def snapshot(self, phase, done):
        try:
            # Two snapshots at most: <= 2*(4+1)*2 + (4+1) slow list
            # plus one final (4+1) list = <= 30 seconds of probe work.
            if not self.list_sampled:
                self.list_sampled = True
                # Do not probe a list command already known to be slow with
                # another list. Cleanup readback is the only later attempt.
                result = ({"status": "active_list"} if phase == "list" else
                          self.probe(["xcrun", "simctl", "list", "devices", "--json"]))
                self.emit(phase=phase, event="slow_devices", **self.device_states(result))
            if done.is_set():
                return
            result = self.probe(["ps", "-axo", "comm="])
            names = {"simctl", "CoreSimulatorService", "com.apple.CoreSimulator.CoreSimulatorService",
                     "Simulator", "SimulatorTrampoline", "simdiskimaged", "xcodebuild"}
            counts = {name: 0 for name in sorted(names)}
            if result.get("status") == "ok":
                for line in result["data"].decode(errors="replace").splitlines():
                    name = Path(line.strip()).name
                    if name in counts:
                        counts[name] += 1
            self.emit(phase=phase, event="slow_processes", probe=result.get("status"), counts=counts)
            if done.is_set():
                return
            result = self.probe(["vm_stat"])
            memory = {}
            if result.get("status") == "ok":
                for name, value in re.findall(r"^(Pages free|Pages active|Pages wired down|Pages occupied by compressor):\s+(\d+)\.",
                                              result["data"].decode(errors="replace"), re.MULTILINE):
                    memory[name] = int(value)
            self.emit(phase=phase, event="slow_resources", probe=result.get("status"), pages=memory,
                      load=list(os.getloadavg()), disk_free_bytes=shutil.disk_usage(self.temp).free)
        except Exception as error:
            self.emit(phase=phase, event="probe_failed", error=type(error).__name__)

    def call(self, phase, operation):
        started = time.monotonic()
        done = threading.Event()
        self.emit(phase=phase, event="start", monotonic=started)
        if self.samples < 2 and (self.worker is None or not self.worker.is_alive()):
            # Count actual snapshots, not fast phases whose observer is cancelled.
            def observe():
                if not done.wait(10):
                    self.samples += 1
                    self.snapshot(phase, done)
            try:
                self.worker = threading.Thread(target=observe, daemon=True)
                self.worker.start()
            except Exception as error:
                self.emit(phase=phase, event="probe_failed", error=type(error).__name__)
        try:
            result = operation()
        except BaseException as error:
            self.emit(phase=phase, event="end", elapsed=time.monotonic() - started,
                      outcome=type(error).__name__)
            raise
        else:
            self.emit(phase=phase, event="end", elapsed=time.monotonic() - started, outcome="ok")
            return result
        finally:
            done.set()  # Never join an observer on an operation's deadline path.

    def finish(self):
        try:
            if self.worker is not None:
                self.worker.join(timeout=5)
            if self.owned is not None:
                result = self.probe(["xcrun", "simctl", "list", "devices", "--json"])
                states = self.device_states(result)
                outcome = "deleted" if states["owned"] == "absent" else (
                    "unknown" if states["owned"] == "unknown" else "still_present")
                self.emit(phase="readback", event="end", outcome=outcome, **states)
        except Exception as error:
            self.emit(phase="readback", event="end", outcome="unknown", error=type(error).__name__)


def stop_process(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


@contextmanager
def show_home_env(required, env, temp):
    if not any(selector.startswith(PREFIX) for selector in required):
        yield dict(env)
        return
    # The job's device can contain other tests' state. Own a new device with the
    # same runtime/type instead of resetting that device's entire keychain.
    diagnostics = FixtureDiagnostics(env["SIMULATOR_ID"], temp)
    devices = json.loads(diagnostics.call("list", lambda: subprocess.check_output(
        ["xcrun", "simctl", "list", "devices", "--json"])))
    matches = [(runtime, device) for runtime, rows in devices["devices"].items()
               for device in rows if device["udid"] == env["SIMULATOR_ID"]]
    if len(matches) != 1:
        raise ValueError("Cannot identify the fixture simulator runtime")
    runtime, source = matches[0]
    owned = None
    proc = None
    previous = signal.getsignal(signal.SIGTERM)

    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    try:
        with tempfile.TemporaryDirectory(dir=temp, prefix="show-home-") as directory:
            root = Path(directory)
            config, cert, key, ready = (root / name for name in ("tls.cnf", "cert.pem", "key.pem", "ready.json"))
            config.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
                              "[dn]\nCN=Avibe disposable Show test\n[ext]\n"
                              "subjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n"
                              "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign\n"
                              "extendedKeyUsage=serverAuth\n")
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-config", str(config), "-keyout", str(key), "-out", str(cert)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
            key.chmod(0o600)
            owned = diagnostics.call("create", lambda: subprocess.check_output(
                ["xcrun", "simctl", "create", "Avibe Show Home CI", source["deviceTypeIdentifier"], runtime], text=True)).strip()
            if not re.fullmatch(r"[0-9A-Fa-f-]{36}", owned):
                raise ValueError("Unexpected created simulator identifier")
            diagnostics.owned = owned
            try:
                diagnostics.call("boot", lambda: subprocess.run(
                    ["xcrun", "simctl", "boot", owned], check=True, timeout=60))
                diagnostics.call("bootstatus", lambda: subprocess.run(
                    ["xcrun", "simctl", "bootstatus", owned, "-b"], check=True, timeout=180))
                diagnostics.call("trust", lambda: subprocess.run(
                    ["xcrun", "simctl", "keychain", owned, "add-root-cert", str(cert)], check=True, timeout=120))
                proc = subprocess.Popen(["node", "ios/scripts/show_home_fixture.mjs", "--cert", str(cert),
                                         "--key", str(key), "--report", str(ready), "--cache", str(root / "vite")])
                deadline = time.monotonic() + 60
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        report = json.loads(ready.read_text())
                    except (FileNotFoundError, json.JSONDecodeError):
                        time.sleep(0.1)
                        continue
                    if report.get("pid") != proc.pid or not re.fullmatch(
                        r"https://127\.0\.0\.1:[1-9]\d{0,4}/e2e/show-home-native/fixture\.html", report.get("url", "")
                    ):
                        raise ValueError("Invalid Show Home fixture readiness")
                    yield {**env, "SIMULATOR_ID": owned, "TEST_RUNNER_AVIBE_FIXTURE_SHOW_HOME_URL": report["url"]}
                    break
                else:
                    raise RuntimeError("Show Home fixture did not become ready")
            finally:
                # Cleanup failures must neither skip another owned resource nor
                # replace the original setup/consumer failure (including signals).
                primary = sys.exc_info()[1]
                cleanup_errors = []
                if proc is not None:
                    try:
                        stop_process(proc)
                    except Exception as error:
                        print(f"Show Home server cleanup failed: {error}", file=sys.stderr, flush=True)
                        cleanup_errors.append(error)
                for operation in ("shutdown", "delete"):
                    try:
                        diagnostics.call(operation, lambda: subprocess.run(
                            ["xcrun", "simctl", operation, owned], check=True, timeout=60))
                    except Exception as error:
                        print(f"Show Home simulator {owned} {operation} failed: {error}", file=sys.stderr, flush=True)
                        cleanup_errors.append(error)
                    else:
                        if operation == "delete":
                            print(f"Deleted owned simulator {owned}", flush=True)
                if primary is None and cleanup_errors:
                    raise cleanup_errors[0]
    finally:
        signal.signal(signal.SIGTERM, previous)
        diagnostics.finish()
