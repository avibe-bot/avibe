"""Scoped HTTPS consumer fixture; its certificate is trusted only by its own simulator."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time


PREFIX = "AvibeSheetFixtureTests/ShowHomeScreenUITests/"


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
    devices = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "devices", "--json"]))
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
            owned = subprocess.check_output(["xcrun", "simctl", "create", "Avibe Show Home CI",
                                             source["deviceTypeIdentifier"], runtime], text=True).strip()
            if not re.fullmatch(r"[0-9A-Fa-f-]{36}", owned):
                raise ValueError("Unexpected created simulator identifier")
            try:
                subprocess.run(["xcrun", "simctl", "boot", owned], check=True, timeout=60)
                subprocess.run(["xcrun", "simctl", "bootstatus", owned, "-b"], check=True, timeout=180)
                subprocess.run(["xcrun", "simctl", "keychain", owned, "add-root-cert", str(cert)], check=True, timeout=30)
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
                        subprocess.run(["xcrun", "simctl", operation, owned], check=True, timeout=60)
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
