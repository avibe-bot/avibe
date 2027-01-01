"""How long does a message wait while the engine list is read, or a new engine is fetched? lock.py WORK SOURCE, with the Python of the installed Avibe.

MODE silent: the address of the list is reached and never answers. MODE slow: the real list and the real mirror over a line of RATE bytes a second.
MODE stop: the engine stands still on its way, and he stops Avibe.
One message after the other is written, each as soon as the one before is answered.
"""
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK, SOURCE = sys.argv[1], sys.argv[2]
MODE, RATE = os.environ["MODE"], int(os.environ.get("RATE") or 0)
NEW = "model-hub-engine-v8.1.37-5"
sys.argv = [sys.argv[0], WORK, SOURCE, str(HERE / "engines/v8.1.37-5.json")]
sys.path[:0] = [str(HERE), str(HERE.parent / "halfb")]
import engine_channel_e2e as e  # noqa: E402
import scene  # noqa: E402

bad, n, waits = [], 0, []
a = e.Avibe("one", automatic=False)
a.env.update(HTTPS_PROXY=scene.line.open_line(), https_proxy="", NO_PROXY="127.0.0.1,localhost")
a.env.pop("https_proxy")


def write():
    global n
    n += 1
    took = scene.answered(service, chat, n, 1500)
    waits.append((round(time.monotonic() - began, 1), took))
    if took is None or took > 4:
        print(f"    a message written {waits[-1][0] - (took or 1500):.0f} s after the start waited {took} s", flush=True)
    return took


try:
    a.run("vibe", "runtime", "prepare", check=False, timeout=900)
    a.start()
    service = scene.Service(f"http://127.0.0.1:{e.PORT}")
    a.run_engine()
    began = time.monotonic()
    chat = scene.prepare(service, WORK)
    usual = [write() for _ in range(3)]
    e.say("at work with its own engine", avibe=e.vibe.__version__, usual=usual, **a.facts())
    began, waits[:] = time.monotonic(), []
    if MODE == "silent":
        scene.line.SILENT.add("dl.avibe.bot")
        a.api("/api/dependencies/model-hub-engine/check", {})
        time.sleep(1.5)
        while time.monotonic() - began < 90:
            write()
            time.sleep(1)
        e.say("the list is asked and its address never answers", asked=scene.line.held, longest_wait=max(w or 1500 for _, w in waits), messages=len(waits), **a.facts())
    elif MODE == "stop":
        scene.line.BREAK.update(after=5_000_000, how="stall")
        a.api("/api/dependencies/model-hub-engine/update", {})
        e.until(lambda: scene.line.held, "the engine stands still on its way", 120)
        time.sleep(3)
        write()
        at = time.monotonic()
        a.stop()
        left = [each for each in __import__("subprocess").run(["pgrep", "-af", str(a.home)], capture_output=True, text=True).stdout.splitlines() if "pgrep" not in each]
        e.say("he stops Avibe while the engine stands still on its way", took=round(time.monotonic() - at, 1), still_running=[each[:160] for each in left], message_before=waits[-1])
    else:
        scene.line.RATE[0] = RATE
        a.api("/api/dependencies/model-hub-engine/update", {})
        time.sleep(1.5)
        while a.row().get("active_release") != NEW and time.monotonic() - began < 1500:
            write()
            time.sleep(1)
        took = round(time.monotonic() - began)
        write()
        e.say("a new engine is fetched over a slow line", rate=RATE, changed_after=took, longest_wait=max(w or 1500 for _, w in waits), messages=len(waits), lines=scene.line.passed[-4:], **a.facts())
    print("RESULT", MODE, RATE or "", e.vibe.__version__, "the longest wait:", max(w or 1500 for _, w in waits), "s", flush=True)
except BaseException as error:  # noqa: BLE001
    bad.append(f"{type(error).__name__}: {error}"[:1200])
    print("\n".join(line[:300] for line in a.log().splitlines() if "ngine" in line)[-5000:], flush=True)
finally:
    a.stop()
print("RED " + str(bad) if bad else "DONE", flush=True)
sys.exit(bool(bad))
