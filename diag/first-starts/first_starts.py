"""First starts of a new Avibe over an installed 3.2.14 whose machine does not have the new engine yet.

first_starts.py WORK OLD_VENV NEW_VENV COUNT. Nobody opens a page or sends a message: is the new engine up by itself?
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

WORK, OLD, NEW, COUNT = Path(sys.argv[1]).resolve(), Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4])
HOME, SNAP, OUT, PORT = WORK / "home", WORK / "snapshot", WORK / "out", 5123
LIMIT = float(os.environ.get("LIMIT", "120"))
OUT.mkdir(parents=True, exist_ok=True)
rows = []


def engine_of(venv):
    path = next(venv.glob("lib/python*/site-packages/vibe/model_hub_runtime/cliproxyapi_manifest.json"))
    m = json.loads(path.read_text())
    return m["asset_release_tag"], next(a["binary_sha256"] for a in m["assets"] if a["platform"] == "linux-amd64")


def env(venv):
    return {"HOME": str(HOME), "AVIBE_HOME": str(HOME / ".avibe"), "TMPDIR": str(HOME / "tmp"), "LANG": "C.UTF-8", "USER": "runner",
            "PATH": f"{venv}/bin:{HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin", "NO_PROXY": "127.0.0.1,localhost",
            "VIBE_INSTALL_SKIP_ASKILL": "1", "VIBE_ASKILL_AUTO_UPDATE": "0", "VIBE_SHOW_RUNTIME_OFFLINE": "1", "VIBE_TMUX_OFFLINE": "1", "VIBE_CLOUDFLARED_OFFLINE": "1"}


def run(venv, *cmd, check=True, timeout=900):
    r = subprocess.run(cmd, env=env(venv), cwd=HOME, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{cmd[:3]} exited {r.returncode}: {r.stdout[-1200:]} {r.stderr[-1200:]}")
    return r


def running():
    """SHA-256 of the engine program that runs for this home."""
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            exe = os.readlink(proc / "exe")
            if exe.startswith(str(HOME)) and "cli-proxy-api" in exe:
                return hashlib.sha256(Path(exe).read_bytes()).hexdigest()
        except OSError:
            continue
    return None


def mine():
    return [p.name for p in Path("/proc").glob("[0-9]*") if _belongs(p)]


def _belongs(p):
    try:
        return f"HOME={HOME}\0".encode() in (p / "environ").read_bytes()
    except OSError:
        return False


def wait(check, seconds, step=0.2):
    begin = time.monotonic()
    while time.monotonic() - begin < seconds:
        if check():
            return round(time.monotonic() - begin, 1)
        time.sleep(step)
    return None


def api(path, body):
    base = f"http://127.0.0.1:{PORT}"
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    token = json.load(opener.open(f"{base}/api/csrf-token", timeout=20))["csrf_token"]
    req = urllib.request.Request(base + path, json.dumps(body).encode(), {"Content-Type": "application/json", "Origin": base, "X-Vibe-CSRF-Token": token})
    return json.load(opener.open(req, timeout=120))


def stop(venv):
    run(venv, "vibe", "stop", check=False, timeout=180)
    if wait(lambda: not mine(), 40, 0.5) is None:
        subprocess.run(["kill", "-9", *mine()], check=False)
        time.sleep(1)


old_tag, old_sum = engine_of(OLD)
new_tag, new_sum = engine_of(NEW)
assert old_sum != new_sum
(HOME / "tmp").mkdir(parents=True)
code = ("from config import paths; from core.services import settings\npaths.ensure_data_dirs(); c = settings.default_config()\n"
        f"c.ui.setup_host='127.0.0.1'; c.ui.setup_port={PORT}; c.ui.open_browser=False\n"
        "c.setup_completed=True; c.language='zh'; c.platforms.enabled=[]; c.platforms.primary='avibe'\n"
        "c.update.auto_update=False\nc.save(paths.get_config_path())\n")
if os.environ.get("FRESH"):  # a new machine: only the settings are there
    run(NEW, f"{NEW}/bin/python", "-c", code)
else:
    run(OLD, f"{OLD}/bin/python", "-c", code)
    run(OLD, "vibe", "runtime", "prepare", check=False)
    run(OLD, "vibe", "start", "--no-open-browser", timeout=300)
    for _ in range(60):
        try:
            api("/api/models/runtime/start", {})
            break
        except Exception as e:  # noqa: BLE001 - it is still starting
            last = e
            time.sleep(2)
    else:
        raise SystemExit(f"the old Hub did not start: {last!r}")
    assert wait(lambda: running() == old_sum, 180) is not None, "the old engine never ran"
    time.sleep(3)
    stop(OLD)
    assert not mine() and running() is None
    assert not [p for p in (HOME / ".avibe").rglob("cli-proxy-api") if hashlib.sha256(p.read_bytes()).hexdigest() == new_sum]
subprocess.run(["cp", "-a", str(HOME), str(SNAP)], check=True)
EXTRA = {}
GATE = [0.0]
if os.environ.get("SLOW") or os.environ.get("NONET"):  # everything the new Avibe fetches comes at about 5 Mbit/s: the engine alone takes a minute and a half
    import socket
    import socketserver

    class Slow(socketserver.BaseRequestHandler):
        def handle(self):
            if time.monotonic() < GATE[0]:
                return  # no net
            head = b""
            while b"\r\n\r\n" not in head:
                head += self.request.recv(4096)
            host, port = head.split()[1].decode().rsplit(":", 1)
            with socket.create_connection((host, int(port)), 30) as far:
                self.request.sendall(b"HTTP/1.1 200 OK\r\n\r\n")

                def up():
                    while data := self.request.recv(65536):
                        far.sendall(data)

                threading.Thread(target=up, daemon=True).start()
                while data := far.recv(16384):
                    self.request.sendall(data)
                    if os.environ.get("SLOW"):
                        time.sleep(len(data) / 625_000)

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = allow_reuse_address = True

        def handle_error(self, *_):
            pass

    slow = Server(("127.0.0.1", 0), Slow)
    threading.Thread(target=slow.serve_forever, daemon=True).start()
    EXTRA = {"HTTPS_PROXY": f"http://127.0.0.1:{slow.server_address[1]}", "https_proxy": f"http://127.0.0.1:{slow.server_address[1]}"}
print(json.dumps({"old": old_tag, "new": new_tag, "starts": COUNT}), flush=True)

def page(stop_asking, asked):
    """What an open page asks again and again while the service comes up."""
    while not stop_asking.is_set():
        for path in ("/api/version", "/api/models/runtime/status", "/api/dependencies"):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=20).read()
                asked[0] += 1
            except Exception:  # noqa: BLE001 - not up yet, or not for us
                pass
        if os.environ.get("PRESS"):  # and somebody presses "install" while it comes up
            try:
                api("/api/models/runtime/install", {})
                asked[0] += 1000
            except Exception:  # noqa: BLE001 - not up yet, or busy
                pass
        stop_asking.wait(0.3)


def engine_pid():
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if "cli-proxy-api" in os.readlink(proc / "exe") and os.readlink(proc / "exe").startswith(str(HOME)):
                return proc.name
        except OSError:
            continue
    return None


if os.environ.get("RESTART"):  # one machine, the engine is there; the service is restarted again and again
    log = HOME / ".avibe/logs/vibe_remote.log"
    subprocess.run(["vibe", "start", "--no-open-browser"], env=env(NEW), cwd=HOME, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
    assert wait(lambda: running() == new_sum, 120) is not None
    for n in range(1, COUNT + 1):
        time.sleep(4)
        before, size, begin = engine_pid(), log.stat().st_size, time.monotonic()
        done, asked = threading.Event(), [0]
        if os.environ.get("PAGE"):
            threading.Thread(target=page, args=(done, asked), daemon=True).start()
        p = subprocess.Popen(["vibe", "restart"], env=env(NEW), cwd=HOME, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        up = wait(lambda: engine_pid() not in (None, before), LIMIT)
        try:
            p.wait(120)
        except subprocess.TimeoutExpired:
            p.kill()
        time.sleep(1)
        done.set()
        text = log.read_bytes()[size:].decode(errors="replace")
        row = {"start": n, "engine up by itself after s": up, "crossings": text.count("install_already_running"), "resume failed": len(re.findall("runtime resume failed", text)),
               "check failed": text.count("lifecycle check failed"), "restart command": p.returncode, "page asked": asked[0]}
        rows.append(row)
        print(json.dumps(row), flush=True)
        (OUT / "rows.json").write_text(json.dumps(rows, indent=1))
        if up is None or row["crossings"]:
            (OUT / f"log-{n}.txt").write_text("\n".join(x for x in text.splitlines() if re.search("model_hub|engine|install|Traceback|Error|tartup phase|hutdown", x))[-200000:])
        if up is None:  # somebody asks for it, as the next message would
            api("/api/models/runtime/start", {})
            wait(lambda: running() == new_sum, 60)
    stop(NEW)
    COUNT = 0

for n in range(1, COUNT + 1):
    shutil.rmtree(HOME)
    subprocess.run(["cp", "-a", str(SNAP), str(HOME)], check=True)
    log = HOME / ".avibe/logs/vibe_remote.log"
    size = log.stat().st_size if log.exists() else 0
    begin = time.monotonic()
    GATE[0] = begin + float(os.environ.get("NONET", "0"))
    p = subprocess.Popen(["vibe", "start", "--no-open-browser"], env={**env(NEW), **EXTRA}, cwd=HOME, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    done, asked = threading.Event(), [0]
    if os.environ.get("PAGE"):
        threading.Thread(target=page, args=(done, asked), daemon=True).start()
    without = None
    if os.environ.get("NONET"):  # what runs while there is no net
        time.sleep(float(os.environ["NONET"]) - 5)
        now = running()
        without = "new" if now == new_sum else "old" if now == old_sum else now
    up = wait(lambda: running() == new_sum, LIMIT)
    while up is not None:  # a trial run of the engine is no start: it has to stay
        time.sleep(4)
        if running() == new_sum:
            break
        up = wait(lambda: running() == new_sum, LIMIT)
    up = None if up is None else round(time.monotonic() - begin - 4, 1)
    total = round(time.monotonic() - begin, 1)
    try:
        p.wait(120)
    except subprocess.TimeoutExpired:
        p.kill()
    time.sleep(2)
    done.set()
    text = log.read_bytes()[size:].decode(errors="replace") if log.exists() and log.stat().st_size >= size else log.read_text(errors="replace")
    row = {"start": n, "engine up by itself after s": up, "ran without a net": without, "which": "new" if running() == new_sum else "old" if running() == old_sum else running(),
           "crossings": text.count("install_already_running"), "resume failed": len(re.findall("runtime resume failed", text)),
           "check failed": text.count("lifecycle check failed"), "start command": p.returncode, "page asked": asked[0], "watched s": total}
    rows.append(row)
    print(json.dumps(row), flush=True)
    (OUT / "rows.json").write_text(json.dumps(rows, indent=1))
    if up is None or row["crossings"]:
        (OUT / f"log-{n}.txt").write_text("\n".join(x for x in text.splitlines() if re.search("model_hub|engine|install|Traceback|Error", x))[-200000:])
    print("\n".join(x[:260] for x in text.splitlines() if "could not be fetched" in x or "runtime resume" in x), flush=True)
    stop(NEW)
    if os.environ.get("BACK"):  # back to the version before, and there is no net
        subprocess.run(["vibe", "start", "--no-open-browser"], env={**env(OLD), "HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"}, cwd=HOME, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
        t = wait(lambda: running() == old_sum, 60)
        time.sleep(6)
        print("RESULT back without a net: the old engine runs", "after" if t is not None and running() == old_sum else "NOT", t, "s", flush=True)
        stop(OLD)

print("RESULT", json.dumps({"starts": len(rows), "up by themselves": sum(r["engine up by itself after s"] is not None for r in rows),
                            "with a crossing": sum(bool(r["crossings"]) for r in rows), "slowest s": max((r["engine up by itself after s"] or -1) for r in rows)}))
