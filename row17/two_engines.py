"""_tmp/scenes/engine-tries-again.md on an installed service, a night in eight minutes. two_engines.py WORK VENV kills|fails after|before

The real engine stands behind a wrapper: it runs, or only fails, or kills the service each time it is started. Something brings the service back
each time, at once: the worst case. `after` has the steps of a try divided by sixty; `before` is the version without them, as it is.
"""
import json
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
import fake_engine  # noqa: E402
import kit  # noqa: E402
import tape  # noqa: E402

WORK, VENV, HARM, AFTER = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3], sys.argv[4] == "after"
NIGHT = 480 if AFTER else 150
STATE, bad = WORK / "engine", []
NAMES = ["WARM", "N1", "N2", "T1", "E1", "E2", "E3", "STOP", "LATE"]
for name in NAMES:
    tape.SCRIPT[f"M-{name}"] = [("text", f"{name}-OK")]


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


def mode(word):
    (STATE / "mode").write_text(word)


cached, packed = fake_engine.wrap(VENV, STATE, AFTER)
s = kit.Service(VENV, WORK)
for folder in (WORK / "home", s.home, kit.PROBE):
    folder.mkdir(parents=True, exist_ok=True)
mode("runs")
tape.serve(kit.PORT, WORK / "replay.jsonl")
s.python(kit.SEED)
runtime = Path(s.python("from vibe.model_hub_runtime.installer import EngineRuntimeManager as M; print(M().runtime_dir)").strip().splitlines()[-1])
(runtime / "downloads").mkdir(parents=True, exist_ok=True)
(runtime / "downloads" / cached).write_bytes(packed)


def provider(label):
    return s.api("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name=label, base_url=f"http://127.0.0.1:{kit.PORT}/v1", key=f"inert-6972-{label}"))["source"]


def starts():
    path = STATE / "starts"
    return [(int(line.split()[0]), line.split()[1]) for line in path.read_text().splitlines()] if path.exists() else []


def quiet(ask, other=None):
    try:
        return ask()
    except (OSError, RuntimeError, ValueError, KeyError):
        return other


s.vibe("start")
s.version = s.until(lambda: s.api("version")["current"], 120, "the service answers")
s.until(lambda: "vibey" in {each["backend"] for each in s.api("agents")["agents"]}, 60, "the backend is there")
source = s.until(lambda: provider("Tape"), 120, "the provider is taken")
have = s.api("models/agents/vibey/models")["agent"].get("catalog_models") or []
if kit.MODEL not in {each.get("id") for each in have}:
    s.api("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": kit.MODEL, "origin": "manual"}]}, "PUT")
s.api(f"models/agents/vibey/chain?model={kit.MODEL}", {"hops": [{"source_id": source["id"], "model_id": kit.MODEL}]}, "PUT")
chats = {each: s.new_chat(f"Chat {each}") for each in ("WARM", "N1", "N2", "T1", "E1", "E2", "E3", "STOP")}


def said():
    return {each: [(r.get("text") or "").strip() for r in quiet(lambda chat=chat: s.page(chat), []) if r["author"] != "user" and "-OK" in (r.get("text") or "")] for each, chat in chats.items()}


def asked():
    return [x["case"] for x in tape.SEEN]


def line(chat):
    """What the page has to say of it."""
    waits = quiet(lambda: s.api(f"sessions/{chats[chat]}/turn-state").get("model_recovery"), None) or []
    return [(w.get("reason"), w.get("next_eligible_at")) for w in waits]


s.say(chats["WARM"], "CASE-M-WARM")
s.until(lambda: said()["WARM"] == ["WARM-OK"], 120, "the wrapped engine serves")
print(f"== {s.version}, {HARM}, {'after' if AFTER else 'before'}: the engine has run, {len(starts())} starts", flush=True)

time.sleep(8)
ordinary = asked().count("M-WARM")
downs, keep = [], threading.Event()


def keeper():
    """Whatever it is that brings Avibe back."""
    while not keep.is_set():
        if not subprocess.run(["pgrep", "-f", "service_main.py"], capture_output=True).stdout.strip():
            downs.append(time.time())
            try:
                s.vibe("start")
            except (SystemExit, subprocess.TimeoutExpired) as error:
                print("    vibe start:", str(error)[:200].replace("\n", " "), flush=True)
        time.sleep(0.3)


threading.Thread(target=keeper, daemon=True).start()
mode(HARM)
before = len(starts())
subprocess.run(["pkill", "-9", "-f", f"{STATE}/real"])
night = time.time()
s.say(chats["N1"], "CASE-M-N1")
quiet(lambda: s.say(chats["N2"], "CASE-M-N2"))
at = datetime.now(timezone.utc) + timedelta(seconds=45)
later = [(60, "N2"), (120, "STOP"), (150, "E1"), (240, "E2"), (330, "E3")]
task, stopped, seen, spoken = False, False, [], set()
while time.time() - night < NIGHT:
    t = time.time() - night
    if t > 30 and not task:
        task = quiet(lambda: s.vibe("task", "add", "--name", "night", "--at", (datetime.now(timezone.utc) + timedelta(seconds=8)).isoformat(timespec="seconds"), "--session-id", chats["T1"], "--message", "CASE-M-T1 It is night."), False)
    for due, each in later:
        if t > due and each not in spoken:
            if quiet(lambda: any("CASE-M-" + each in (r.get("text") or "") for r in s.page(chats[each])), False) or quiet(lambda: s.say(chats[each], f"CASE-M-{each}")):
                spoken.add(each)
    if t > 135 and "STOP" in spoken and not stopped and line("STOP"):
        stopped = bool(quiet(lambda: s.api(f"sessions/{chats['STOP']}/cancel", {})))
        print(f"    he stops the message in chat STOP at second {round(t)}: {stopped}", flush=True)
    now = line("N1")
    if now and (not seen or seen[-1][1] != now):
        seen.append((round(t), now))
    time.sleep(1)
tried = [round(at - night) for at, word in starts()[before:] if word == HARM]
print(f"    it was started {len(tried)} times, at second {tried}", flush=True)
print(f"    the service went down {len(downs)} times, at second {[round(at - night) for at in downs]}", flush=True)
print("    what the page says of the first message:", json.dumps(seen[:14]), flush=True)
print("    what stands in its chat:", json.dumps([(r.get("type"), (r.get("text") or "")[:160]) for r in quiet(lambda: s.page(chats["N1"]), [])]), flush=True)
must(not any("N1-OK" in each or "N2-OK" in each for each in said().values() for each in each), "nothing is answered while the engine does not run")
added = quiet(lambda: bool(provider("Second")), False)
if AFTER:
    must(added, "a provider can be added meanwhile")
    must(any(reason == "engine_does_not_start" and when for _t, rows in seen for reason, when in rows), "the page is told why it waits, and until when")
    if HARM == "fails":
        must(not downs, "nobody else's work was interrupted")
        must(6 <= len(tried) <= 40, "it was tried again and again")
    else:
        must(len(downs) <= 9, "after the first ones it took the service down ever more rarely")
        last = [b - a for a, b in zip(tried, tried[1:])]
        must(any(gap >= 55 for gap in last) and (len(last) < 2 or max(last) >= 60), f"the time between grows: {last}")
else:
    print(f"    a provider could be added: {added}", flush=True)
mode("runs")
there = time.time()
WANT = {"WARM", "N1", "N2", "T1", *(each for each in spoken)} - {"STOP"} if AFTER else set()
while time.time() - there < (330 if AFTER else 60):
    if AFTER and all(f"M-{each}" in asked() for each in WANT):
        time.sleep(6)
        break
    time.sleep(1)
print(f"    {round(time.time() - there)} s after the engine would run again, nobody pressed anything; asked at the provider: {asked()}", flush=True)
if AFTER:
    for each in sorted(WANT):
        # The second request of a new chat asks for its title: the healthy one, WARM, shows how many are ordinary.
        must(1 <= asked().count(f"M-{each}") <= ordinary, f"{each} reached the provider as often as in a healthy chat: {asked().count(f'M-{each}')} of {ordinary}")
        must(each == "T1" or said()[each] == [f"{each}-OK"], f"{each} is answered once: {said()[each]}")
        if each != "T1" and said()[each] != [f"{each}-OK"]:
            print("       its chat:", json.dumps([(r.get("type"), (r.get("text") or "")[:200]) for r in quiet(lambda each=each: s.page(chats[each]), [])]), flush=True)
    must(stopped and "M-STOP" not in asked() and not said()["STOP"], f"what he stopped while it waited never ran: stopped {stopped}, {asked().count('M-STOP')} times at the provider")
    keep.set()
    until_now = asked()
    s.vibe("restart")
    s.until(lambda: s.api("version")["current"], 120, "the service answers again")
    time.sleep(20)
    must(asked() == until_now, "after another restart nothing is asked again")
    quiet(lambda: s.say(chats["WARM"], "CASE-M-LATE"))
    s.until(lambda: "LATE-OK" in said()["WARM"], 60, "the next message is answered")
    must(True, "and a chat goes on as always")
else:
    print("    answered by itself:", {k: v for k, v in said().items() if v}, flush=True)
if bad:
    for path in sorted((s.home / "logs").glob("vibe_remote.log*")):
        print("\n".join(re.findall(r".*(?:ngine|ournal|recover).*", path.read_text(errors="replace"))[-60:]), flush=True)
keep.set()
quiet(s.stop)
print("RED: " + "; ".join(bad) if bad else "ALL GREEN", flush=True)
sys.exit(bool(bad))
