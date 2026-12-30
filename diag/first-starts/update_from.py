"""An installed 3.2.14 is updated to a wheel while a person goes on writing. What do they notice of the new engine?

update_from.py WORK VENV_WITH_PSUTIL BASE_WHEEL NEW_WHEEL button|command fast|KBIT_PER_S. The kit, the provider and the model are the prober's.
"""
import hashlib
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, "halfb")
import kit  # noqa: E402
import tape  # noqa: E402

WORK, BASE, NEW, HOW, LINE = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve(), sys.argv[4], sys.argv[5]
RATE = 0 if LINE == "fast" else int(LINE) * 125
SLOW_HOSTS = ("dl.avibe.bot", "github.com", "githubusercontent.com")
asked = []
begin = [None]  # the line is slow from the update on; the installed version has its engine by then


class Line(socketserver.BaseRequestHandler):
    """The engine's hosts at the pace of the line, everything else as it comes."""

    def handle(self):
        head = b""
        while b"\r\n\r\n" not in head:
            head += self.request.recv(4096)
        host, port = head.split()[1].decode().rsplit(":", 1)
        slow = RATE and begin[0] and host.endswith(SLOW_HOSTS)
        with socket.create_connection((host, int(port)), 30) as far:
            self.request.sendall(b"HTTP/1.1 200 OK\r\n\r\n")

            def up():
                try:
                    while data := self.request.recv(65536):
                        far.sendall(data)
                except OSError:
                    pass

            threading.Thread(target=up, daemon=True).start()
            total, opened = 0, time.monotonic()
            while data := far.recv(16384):
                self.request.sendall(data)
                total += len(data)
                if slow:
                    time.sleep(len(data) / RATE)
            if host.endswith(SLOW_HOSTS):
                asked.append((host, total, round(time.monotonic() - opened, 1)))


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = allow_reuse_address = True

    def handle_error(self, *_):
        pass


line = Server(("127.0.0.1", 0), Line)
threading.Thread(target=line.serve_forever, daemon=True).start()
PROXY = f"http://127.0.0.1:{line.server_address[1]}"
HOME, BIN = WORK / "home", WORK / "home/.local/bin"
BIN.mkdir(parents=True)
(WORK / "latest.json").write_text('{"info": {"version": "3.3.0"}}')


def env(self):
    return {"LANG": "C.UTF-8", "USER": "runner", "PATH": f"{BIN}:{Path(os.environ['UV']).parent}:/usr/local/bin:/usr/bin:/bin", "HOME": str(HOME), "AVIBE_HOME": str(self.home),
            "UV_TOOL_BIN_DIR": str(BIN), "UV_TOOL_DIR": str(WORK / "uv-tools"), "HTTPS_PROXY": PROXY, "https_proxy": PROXY, "NO_PROXY": "127.0.0.1,localhost",
            "VIBE_SHOW_RUNTIME_OFFLINE": "1", "VIBE_ASKILL_AUTO_UPDATE": "0", "VIBE_INSTALL_SKIP_ASKILL": "1", "VIBE_INSTALL_SKIP_NODE": "1", "VIBE_INSTALL_SKIP_SHOW_RUNTIME": "1",
            "VIBE_INSTALL_SKIP_TMUX": "1", "VIBE_INSTALL_SKIP_AVAULT": "1", "VIBE_TMUX_OFFLINE": "1", "VIBE_GIT_OFFLINE": "1", "VIBE_CLOUDFLARED_OFFLINE": "1",
            "AVIBE_UPGRADE_PACKAGE_SPEC": str(NEW), "AVIBE_UPDATE_METADATA_URL": (WORK / "latest.json").as_uri()}


kit.Service.env = env
probe = kit.Service(WORK / "home/.local", WORK)
probe.home.mkdir(parents=True, exist_ok=True)
done = subprocess.run(["bash", "install-3214.sh"], env={**env(probe), "AVIBE_INSTALL_PACKAGE_SPEC": str(BASE)}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=900)
print("install.sh of 3.2.14:", done.returncode, done.stdout[-300:], flush=True)
assert done.returncode == 0, done.stderr[-2000:]
python = next(p for p in [*WORK.glob("uv-tools/*/bin/python"), *probe.home.glob("runtime/install-generations/**/bin/python")] if (p.parent / "vibe").exists())
(BIN / "python").write_text(f'#!/bin/sh\nexec {python} "$@"\n')
(BIN / "python").chmod(0o755)
print(python, probe.vibe("version").strip() if False else "", flush=True)


def engine_of(wheel):
    text = subprocess.run(["unzip", "-p", str(wheel), "vibe/model_hub_runtime/cliproxyapi_manifest.json"], capture_output=True, check=True).stdout
    m = json.loads(text)
    asset = next(a for a in m["assets"] if a["platform"] == "linux-amd64")
    return m["asset_release_tag"], asset["binary_sha256"], asset["sha256"]


OLD_ENGINE, NEW_ENGINE = engine_of(BASE), engine_of(NEW)
print(json.dumps({"how": HOW, "line": LINE, "old engine": OLD_ENGINE[0], "new engine": NEW_ENGINE[0]}), flush=True)
sums = {}


def running():
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            exe = os.readlink(proc / "exe")
            if "cli-proxy-api" in exe and exe.startswith(str(WORK)):
                if exe not in sums:
                    sums[exe] = hashlib.sha256(Path(exe).read_bytes()).hexdigest()
                return "new" if sums[exe] == NEW_ENGINE[1] else "old"
        except OSError:
            continue
    return None


for n in range(4000):
    tape.SCRIPT[f"M-N{n}"] = [("text", f"Answer {n} of the tape.")]
s = kit.start(WORK / "home/.local", WORK)
(WORK / "project").mkdir()
made = s.api("projects", {"folder_path": str(WORK / "project"), "display_name": "Update"})
made = made.get("project", made)
chat = s.api("sessions", {"project_id": made["id"], "agent_name": "vibey", "model": kit.MODEL, "title": "Update"})["id"]
seen, rows, stop = [], [], threading.Event()


def at():
    return round(time.monotonic() - begin[0], 1) if begin[0] else -1


def look():
    """Every change of what answers and of which engine runs."""
    last = None
    while not stop.is_set():
        try:
            version = s.api("version")["current"]
        except Exception:  # noqa: BLE001 - it is down for a moment
            version = None
        now = {"answers": version, "engine": running(), "archive": bool(list(s.home.glob(f"runtime/model-hub/engine/downloads/{NEW_ENGINE[2]}-*")))}
        if now != last:
            last = now
            seen.append((at(), now))
            print(f"  {at():6} s  {json.dumps(now)}", flush=True)
        time.sleep(0.2)


def ask(n):
    first = time.monotonic()
    while True:  # as a person whose page says that it is offline: again, until it is taken
        try:
            s.say(chat, f"CASE-M-N{n}")
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
        if time.monotonic() - first > 400:
            return None
    while time.monotonic() - first < 400:
        try:
            if any(f"Answer {n} of" in (r.get("text") or "") and r["author"] != "user" for r in s.page(chat)):
                return round(time.monotonic() - first, 1)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.3)
    return None


for n in (0, 1):
    took = ask(n)
    print("before the update: answered after", took, "s", flush=True)
    assert took is not None, s.tail(60)
begin[0] = time.monotonic()
threading.Thread(target=look, daemon=True).start()
if HOW == "button":
    print("button:", json.dumps(s.api("upgrade", {"target_version": "3.3.0", "confirm_interrupt": True}))[:700], flush=True)
else:
    command = subprocess.Popen([str(BIN / "vibe"), "upgrade"], env=s.env(), cwd=WORK, stdin=subprocess.DEVNULL, stdout=open(WORK / "upgrade.txt", "w"), stderr=subprocess.STDOUT)
    threading.Thread(target=lambda: print(f"  {at():6} s  the command ended:", command.wait(), flush=True), daemon=True).start()
pressed, n, after = at(), 2, 0
while after < 3 and at() < 420:
    sent, took = at(), ask(n)
    rows.append((sent, took))
    if took is None or took > 3:
        print(f"  {sent:6} s  message {n}: answered after {took} s", flush=True)
    after += bool(seen and seen[-1][1]["answers"] == "3.3.0" and seen[-1][1]["engine"] == "new")
    n += 1
    time.sleep(0.5)
time.sleep(12)  # the engine stays, and the job is over
stop.set()
time.sleep(0.5)
first = lambda test: next((t for t, now in seen if test(now)), None)  # noqa: E731
new_up = first(lambda now: now["engine"] == "new" and now["answers"] == "3.3.0")
old_gone = max((t for (t, now), (_, before) in zip(seen[1:], seen) if before["engine"] == "old" and now["engine"] != "old"), default=None)
again = {}
for r in s.page(chat):
    if "of the tape." in (r.get("text") or "") and r["author"] != "user":
        again[r["text"]] = again.get(r["text"], 0) + 1
if HOW == "command":
    print("--- vibe upgrade\n" + (WORK / "upgrade.txt").read_text()[-900:], flush=True)
print("asked for:", json.dumps(asked[-12:]), flush=True)
for path in sorted((s.home / "logs").glob("restart*/*")) + sorted((s.home / "logs").glob("*restart*")) + sorted(s.home.glob("runtime/restart*/*.log")):
    if path.is_file():
        print(f"--- {path.name}\n" + "\n".join(x for x in path.read_text(errors="replace").splitlines() if "ngine" in x or "job" in x or "stopping" in x)[-1500:], flush=True)
print("RESULT", json.dumps({"how": HOW, "line": LINE, "pressed s": pressed, "new version answers at": first(lambda now: now["answers"] == "3.3.0"), "archive there at": first(lambda now: now["archive"]),
                            "old engine ends at": old_gone, "new engine up at": new_up, "without an engine s": round(new_up - old_gone, 1) if new_up and old_gone else None,
                            "messages": len(rows), "not answered": sum(t is None for _, t in rows), "answered twice": sum(v > 1 for v in again.values()), "longest wait s": max(t or 999 for _, t in rows),
                            "engine at the end": seen[-1][1]["engine"]}), flush=True)
s.stop()
os._exit(0 if new_up else 1)
