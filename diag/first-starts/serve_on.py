"""The App's kind of update: the old version is stopped, the new one started, its engine not there yet. Somebody goes on writing.

serve_on.py WORK OLD_VENV NEW_VENV KBIT_PER_S|offSECONDS|fast. Which engine answers, when does the new one take over, what does he notice?
Then back to the old version, and up again.
"""
import hashlib
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
import kit  # noqa: E402
import line  # noqa: E402
import tape  # noqa: E402

WORK, OLD, NEW, LINE = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3], sys.argv[4]
OFF = float(LINE[3:]) if LINE.startswith("off") else 0
red, sums, seen, begin = [], {}, [], [None]


def must(good, what):
    print(("ok   " if good else "RED  ") + what, flush=True)
    if not good:
        red.append(what)


def engine_of(venv):
    m = json.loads(next(Path(venv).glob("lib/python*/site-packages/vibe/model_hub_runtime/cliproxyapi_manifest.json")).read_text())
    return m["asset_release_tag"], next(a["binary_sha256"] for a in m["assets"] if a["platform"] == "linux-amd64")


OLD_ENGINE, NEW_ENGINE = engine_of(OLD), engine_of(NEW)


def running():
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            exe = os.readlink(proc / "exe")
            if "cli-proxy-api" in exe and exe.startswith(str(WORK)) and "preflight" not in (proc / "cmdline").read_bytes().decode(errors="replace"):
                if exe not in sums:
                    sums[exe] = hashlib.sha256(Path(exe).read_bytes()).hexdigest()
                return "new" if sums[exe] == NEW_ENGINE[1] else "old"
        except OSError:
            continue
    return None


for n in range(6000):
    tape.SCRIPT[f"M-N{n}"] = [("text", f"Answer {n} of the tape.")]
PROXY = line.open_line()
plain = kit.Service.env
s = kit.start(OLD, WORK)
print(json.dumps({"line": LINE, "old engine": OLD_ENGINE[0], "new engine": NEW_ENGINE[0]}), flush=True)
(WORK / "project").mkdir()
made = s.api("projects", {"folder_path": str(WORK / "project"), "display_name": "On"})
chat = s.api("sessions", {"project_id": made.get("project", made)["id"], "agent_name": "vibey", "model": kit.MODEL, "title": "On"})["id"]
at = lambda: round(time.monotonic() - begin[0], 1)  # noqa: E731


def ask(n, limit=1500):
    first = time.monotonic()
    while time.monotonic() - first < limit:
        try:
            s.say(chat, f"CASE-M-N{n}")
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.4)
    while time.monotonic() - first < limit:
        try:
            if any(f"Answer {n} of" in (r.get("text") or "") and r["author"] != "user" for r in s.page(chat)):
                return round(time.monotonic() - first, 1)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.25)
    return None


stop = threading.Event()


def look():
    last = None
    while not stop.is_set():
        now = running()
        if now != last:
            last = now
            seen.append((at(), now))
            print(f"  {at():6} s  the engine that runs: {now}", flush=True)
        time.sleep(0.1)


def start(venv, limited):
    s.venv = str(venv)
    s.env = (lambda: {**plain(s), "HTTPS_PROXY": PROXY, "https_proxy": PROXY, "NO_PROXY": "127.0.0.1,localhost"}) if limited else (lambda: plain(s))
    begin[0] = time.monotonic()
    if limited:
        line.RATE[0] = int(LINE) * 125 if LINE.isdigit() else 0
        line.OFF_UNTIL[0] = time.monotonic() + OFF
    s.vibe("start")
    version = s.until(lambda: s.api("version")["current"], 120, "the service answers")
    print(f"== {version} answers after {at()} s", flush=True)


must(ask(0) is not None, "the old version answers")
s.stop()
start(NEW, True)
threading.Thread(target=look, daemon=True).start()
n, waits, since_new, restarted = 1, [], 0, LINE != "1000"
while since_new < 4 and at() < 2400:
    sent, took = at(), ask(n)
    waits.append((sent, took))
    if took is None or took > 3:
        print(f"  {sent:6} s  message {n}: answered after {took} s", flush=True)
    since_new += running() == "new"
    n += 1
    time.sleep(1)
    if not restarted and at() > 60:  # He restarts Avibe while it still fetches.
        restarted, asked = True, at()
        s.vibe("stop")
        off = at()
        must(running() is None, f"stopped in the middle of the fetch in {off - asked:.1f} s, no engine left behind: {running()}")
        s.vibe("start")
        s.until(lambda: s.api("version")["current"], 120, "the service answers")
        print(f"  {at():6} s  started again {at() - off:.1f} s later; the engine that runs: {running()}", flush=True)
time.sleep(8)
stop.set()
others = [r.get("text") for r in s.page(chat) if r["author"] != "user" and "of the tape." not in (r.get("text") or "")]
twice = [r["text"] for r in s.page(chat) if r["author"] != "user"]
order = [each for _, each in seen if each]
log = "\n".join(p.read_text(errors="replace") for p in sorted((s.home / "logs").glob("vibe*.log")))
must(bool(order) and order[0] == "old" if LINE != "fast" else bool(order), f"what ran first: {order[:1]}")
must(running() == "new", f"at the end the new one runs; it took over at {next((t for t, e in seen if e == 'new'), None)} s")
must(all(t is not None for _, t in waits) and len(set(twice)) == len(twice), f"{len(waits)} messages, every one answered, once")
must(not others, f"nothing else was said: {others}")
print("    errors in the log:", [x[:230] for x in log.splitlines() if " ERROR " in x or "- ERROR -" in x][-8:], flush=True)
print("    through the line:", json.dumps(line.passed[-6:]), flush=True)
s.stop()
start(OLD, False)
begin[0] = time.monotonic()
took = ask(n)
must(took is not None and running() == "old", f"back on the old version: answered after {took} s, by {running()}")
s.stop()
start(NEW, False)
took = ask(n + 1)
must(took is not None and running() == "new", f"up again: answered after {took} s, by {running()}")
s.stop()
longest = max((t or 9999) for _, t in waits)
print("RESULT", LINE, re.sub("model-hub-engine-", "", f"{OLD_ENGINE[0]} -> {NEW_ENGINE[0]}"), "GREEN" if not red else f"RED {red}", f"longest wait {longest} s, first answer after {waits[0][1]} s", flush=True)
os._exit(bool(red))
