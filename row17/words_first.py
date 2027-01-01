"""_tmp/scenes/words-before-a-model.md, played on an installed service with a stand-in provider. words_first.py WORK VENV before|after

Nobody has added a provider yet. He writes in several chats, a Task falls due behind one of them, he takes one message back, Avibe restarts.
Then the key comes, and nobody presses anything.
"""
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
import kit  # noqa: E402
import tape  # noqa: E402

WORK, VENV, AFTER = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3] == "after"
bad = []
NAMES = ["A1", "A2", "ATASK", "B1", "BGONE", "BRACE", "C1", "D1", "E1", "LATE"]
for name in NAMES:
    tape.SCRIPT[f"M-{name}"] = [("text", f"{name}-OK")]


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


s = kit.Service(VENV, WORK)
for folder in (s.work / "home", s.home, kit.PROBE):
    folder.mkdir(parents=True, exist_ok=True)
tape.serve(kit.PORT, s.work / "replay.jsonl")
s.python(kit.SEED)
s.vibe("start")
s.version = s.until(lambda: s.api("version")["current"], 120, "the service answers")
s.until(lambda: "vibey" in {each["backend"] for each in s.api("agents")["agents"]}, 60, "the backend is there")
print(f"== {s.version}: no provider at all", flush=True)
chats = {name: s.api("sessions", {"project_id": None, "agent_name": "vibey", "title": f"Chat {name}"})["id"] for name in "ABCDE"}


def queue(chat):
    got = s.api(f"sessions/{chats[chat]}/queue")
    return got["queued"]


def waiting():
    return {chat: [((row.get("text") or "")[:24], row.get("waits_for_model"), row.get("requires_explicit_retry"), row.get("retry_reason")) for row in queue(chat)] for chat in chats}


def said():
    """Every answer of the partner, in order, by chat."""
    return {chat: [(r.get("text") or "").strip() for r in s.page(chats[chat]) if r["author"] != "user" and "-OK" in (r.get("text") or "")] for chat in chats}


def asked():
    return [x["case"] for x in tape.SEEN]


def notices(chat):
    return [(r.get("type"), (r.get("text") or "")[:230]) for r in s.page(chats[chat]) if r["author"] != "user"]


def turns():
    return s.rows("SELECT count(*) AS n FROM session_turns")[0]["n"]


s.say(chats["A"], "CASE-M-A1")
time.sleep(4)
s.say(chats["A"], "CASE-M-A2")
at = datetime.now(timezone.utc) + timedelta(seconds=6)
print("    Task:", s.vibe("task", "add", "--name", "noon", "--at", at.isoformat(timespec="seconds"), "--session-id", chats["A"], "--message", "CASE-M-ATASK It is noon.")[:140].replace("\n", " "), flush=True)
for name in ("B1", "BGONE", "BRACE"):
    s.say(chats["B"], f"CASE-M-{name}")
    time.sleep(2)
for name in "CDE":
    s.say(chats[name], f"CASE-M-{name}1")
time.sleep(20)
print("    what waits:", json.dumps(waiting(), ensure_ascii=False), flush=True)
print("    what he reads in chat A:", json.dumps(notices("A"), ensure_ascii=False), flush=True)
gone = next((row["id"] for row in queue("B") if "BGONE" in (row.get("text") or "")), None)
must(gone is not None, "the message he wants back still stands in the queue")
if gone:
    s.api(f"sessions/{chats['B']}/queue/{gone}", method="DELETE")
before = turns()
time.sleep(30)
must(turns() == before, f"while there is no model nothing is tried again and again: {before} Turns, 30 s later {turns()}")
s.vibe("restart")
s.until(lambda: s.api("version")["current"], 120, "the service answers again")
time.sleep(15)
must(not any(said().values()) and not asked(), "nothing ran, also after a restart")
print("    what waits after the restart:", json.dumps(waiting(), ensure_ascii=False), flush=True)

# A provider that only Claude Code may use is no model for these chats.
have = s.api("models/agents/vibey/models")["agent"].get("catalog_models") or []
began = time.monotonic()
source = None
while source is None and time.monotonic() - began < 120:
    try:
        source = s.api("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name="Tape", base_url=f"http://127.0.0.1:{kit.PORT}/v1", key="inert-6972-fixture"))["source"]
    except RuntimeError as error:
        print("    the key is not taken yet:", str(error)[-120:], flush=True)
        time.sleep(3)
print(f"    the key stands after {time.monotonic() - began:.1f} s", flush=True)
have = s.api("models/agents/vibey/models")["agent"].get("catalog_models") or []
if kit.MODEL not in {each.get("id") for each in have}:
    s.api("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": kit.MODEL, "origin": "manual"}]}, "PUT")
s.api(f"models/agents/vibey/chain?model={kit.MODEL}", {"hops": [{"source_id": source["id"], "model_id": kit.MODEL}]}, "PUT")
there = time.monotonic()
race = next((row["id"] for row in queue("B") if "BRACE" in (row.get("text") or "")), None)
try:
    s.api(f"sessions/{chats['B']}/queue/{race}", method="DELETE")
    print(f"    the second one is taken back {time.monotonic() - there:.2f} s after the model is there", flush=True)
except RuntimeError as error:
    print("    too late to take it back:", str(error)[:160], flush=True)
print("    the Agent's model:", [(each.get("name"), each.get("model")) for each in s.api("agents")["agents"] if each.get("backend") == "vibey"], flush=True)

# A Task is answered to nobody: what the model says last in it stands nowhere. That it ran is counted at the provider.
WANT = {"A": ["A1-OK", "A2-OK"], "B": ["B1-OK"], "C": ["C1-OK"], "D": ["D1-OK"], "E": ["E1-OK"]}
when, seen = {}, {}
while time.monotonic() - there < 150:
    now = said()
    for chat, answers in now.items():
        for each in answers:
            when.setdefault(each, round(time.monotonic() - there, 1))
    if now == WANT and "M-ATASK" in asked():
        time.sleep(8)
        break
    time.sleep(0.5)
print("    answered after the model was there:", when, flush=True)
print("    what still waits:", json.dumps({k: v for k, v in waiting().items() if v}, ensure_ascii=False), flush=True)
if AFTER:
    must(said() == WANT, f"each once, in his order, the Task behind his words, the taken ones never: {said()}")
    must("M-ATASK" in asked() and asked().index("M-ATASK") > asked().index("M-A2"), f"the Task ran, behind his words: {asked()}")
    must(not {"M-BGONE", "M-BRACE"} & set(asked()), "what he took back never reached a provider")
    started = s.rows("SELECT session_id, count(*) AS n FROM session_turns WHERE terminal_outcome='completed' GROUP BY session_id")
    print("    finished Turns by chat:", sorted((name, row["n"]) for row in started for name in chats if chats[name] == row["session_id"]), flush=True)
else:
    must(not any(said().values()), f"before: they stand until he presses: {said()}")
s.vibe("restart")
s.until(lambda: s.api("version")["current"], 120, "the service answers again")
time.sleep(20)
again = said()
must(not AFTER or again == WANT, f"after another restart nothing is said twice: {again}")
s.say(chats["C"], "CASE-M-LATE")
time.sleep(1)
if AFTER:
    s.until(lambda: "LATE-OK" in said()["C"], 60, "the next message is answered")
    must(True, "and the chat goes on as always")
print("    what he reads in chat A at the end:", json.dumps(notices("A"), ensure_ascii=False)[:900], flush=True)
s.stop()
print("RED: " + "; ".join(bad) if bad else "ALL GREEN", flush=True)
sys.exit(bool(bad))
