"""The real first list (avibe-bot/avibe#7422) at published versions. real_list.py WORK SOURCE, with the Python of the installed Avibe.

Nothing of the installed Avibe is changed: its own address of the list, its own trusted key, its own setting. It is at work with the engine it
brought along when the list appears on the real mirror. A person writes once a minute, nobody presses anything.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK, SOURCE = sys.argv[1], sys.argv[2]
NEW = (HERE / "engines/v8.1.37-5.json").read_bytes()
sys.argv = [sys.argv[0], WORK, SOURCE, str(HERE / "engines/v8.1.37-5.json")]
sys.path[:0] = [str(HERE), str(HERE.parent / "halfb")]
import engine_channel_e2e as e  # noqa: E402
import scene  # noqa: E402

REAL = e.channel.CHANNEL_INDEX_URL
bad, n, waits = [], 0, []


def list_there():
    try:
        with urllib.request.urlopen(urllib.request.Request(REAL, headers={"User-Agent": "avibe-hosted-look"}), timeout=20) as reply:
            body = json.load(reply)
            return body.get("payload") and True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def pid():
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if os.readlink(proc / "exe").startswith(str(a.data)) and "cli-proxy-api" in os.readlink(proc / "exe"):
                return int(proc.name)
        except OSError:
            continue


def write():
    global n
    n += 1
    took = scene.answered(service, chat, n, 100)
    waits.append(took)
    if took is None:
        bad.append(f"message {n} was not answered")
    return took


a = e.Avibe("one", automatic=True)
try:
    a.run("vibe", "runtime", "prepare", check=False, timeout=900)
    a.start()
    service = scene.Service(f"http://127.0.0.1:{e.PORT}")
    a.run_engine()
    chat = scene.prepare(service, WORK)
    own, mine, before = a.engine(), pid(), list_there()
    has_new = own == e.binary(NEW)
    e.say("installed and at work", avibe=e.vibe.__version__, address=REAL, list_is_there=before, own_engine=e.PIN, already_the_new_one=has_new, **a.facts())
    began = time.monotonic()
    while not list_there():
        if time.monotonic() - began > 100 * 60:
            raise SystemExit("the list did not appear within 100 minutes")
        write()
        time.sleep(45)
    there = time.monotonic()
    e.say("the list is on the mirror", waited_minutes=round((there - began) / 60, 1), messages=len(waits))
    limit = 25 * 60
    while a.engine() != e.binary(NEW) or has_new:
        if time.monotonic() - there > limit:
            break
        took = write()
        time.sleep(max(0, 45 - (took or 0)))
    minutes = round((time.monotonic() - there) / 60, 1)
    if has_new:
        same = a.engine() == own and pid() == mine
        e.say("25 minutes with the list", the_same_engine_still_runs=same, longest_wait=max(w or 999 for w in waits), messages=len(waits), **a.facts())
        if not same:
            bad.append("a home that has this engine already was touched")
    elif a.engine() != e.binary(NEW):
        bad.append("the list was not taken within 25 minutes")
        print(json.dumps(a.facts()), flush=True)
    else:
        through = [write() for _ in range(3)]
        time.sleep(120)
        stays = a.engine() == e.binary(NEW)
        e.say("it changed by itself", after_minutes=minutes, answered_through_it=through, still_there_after_two_minutes=stays, longest_wait=max(w or 999 for w in waits), messages=len(waits), **a.facts())
        if not stays:
            bad.append("the new engine did not stay")
except BaseException as error:  # noqa: BLE001
    bad.append(f"{type(error).__name__}: {error}"[:1200])
    print("\n".join(line[:300] for line in a.log().splitlines() if "ngine" in line)[-5000:], flush=True)
finally:
    a.stop()
print(f"RESULT the real list at {e.vibe.__version__}: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)
sys.exit(1 if bad else 0)
