"""Row 13 of 3.3.0rc2: one provider in the settings that this version does not know. The kit, the provider and the model are the prober's.

row13.py WORK RC1_VENV RC2_VENV. The provider "Relay from tomorrow" gets a field no version knows, and a chat is pinned to it.
"""
import json
import os
import sys
import time

sys.path.insert(0, "halfb")
import kit  # noqa: E402
import tape  # noqa: E402

RC1, RC2, OTHER, NAME = sys.argv[2], sys.argv[3], "gpt-6.3-tomorrow", "Relay from tomorrow"
MODE = os.environ.get("MODE", "unknown")  # known: no new field, all else the same; stay: the field, but never back to rc1
red = []


def check(what, good, seen=""):
    print("ok  " if good else "RED ", what, str(seen)[:600], flush=True)
    if not good:
        red.append(what)


for n in range(9):
    tape.SCRIPT[f"M-R{n}"] = [("text", f"Answer {n} of the tape.")]
s = kit.start(RC2, sys.argv[1])
FILE = s.home / "config/config.json"
hub = lambda: json.loads(FILE.read_text())["model_hub"]  # noqa: E731
row = lambda: next((r for r in hub()["sources"] if r.get("display_name") == NAME), None)  # noqa: E731
b = s.api("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name=NAME, base_url=f"http://127.0.0.1:{kit.PORT}/v1", key="inert-6972-fixture"))["source"]
have = s.api("models/agents/vibey/models")["agent"].get("catalog_models") or []
s.api("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": OTHER, "origin": "manual"}]}, "PUT")
s.api(f"models/agents/vibey/chain?model={OTHER}", {"hops": [{"source_id": b["id"], "model_id": kit.MODEL}]}, "PUT")
known = s.new_chat("The provider it knows")
pinned = s.api("sessions", {"project_id": None, "agent_name": "vibey", "model": OTHER, "title": "The provider from tomorrow"})["id"]


def answer(chat, n, seconds=60):
    """What the chat says to this message: the provider's answer, or what the person reads instead."""
    before = {r["id"] for r in s.page(chat)}
    s.say(chat, f"CASE-M-R{n}")
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        new = [r for r in s.page(chat) if r["id"] not in before and r["author"] != "user" and (r.get("text") or "").strip()]
        if new and s.api(f"sessions/{chat}/turn-state")["foreground"] == "idle":
            return " | ".join(r["text"] for r in new)
        time.sleep(0.4)
    return None


check("both providers answer before", "Answer 0" in str(answer(known, 0)) and "Answer 1" in str(answer(pinned, 1)))
s.stop()
whole = json.loads(FILE.read_text())
mine = next(r for r in whole["model_hub"]["sources"] if r["id"] == b["id"])
if MODE != "known":
    mine["a_field_of_tomorrow"] = {"kept": ["as", "it", "is"]}
FILE.write_text(json.dumps(whole, ensure_ascii=False, indent=2))
KEPT = json.dumps(mine, sort_keys=True)


def asks(what, chat, n, words):
    """One message; when the answer is not the expected one, what stands in the chat and what the service wrote meanwhile."""
    said = answer(chat, n)
    good = words in str(said)
    check(what, good, said)
    if not good:
        for r in s.page(chat)[-6:]:
            print("     row", r.get("type"), r["author"], repr(str(r.get("text"))[:260]), flush=True)
        print("     turn", json.dumps(s.api(f"sessions/{chat}/turn-state"))[:500], flush=True)
        print("     asked of the provider:", [(x["case"], x["step"]) for x in tape.SEEN[-4:]], flush=True)
        for line in s.tail(400).splitlines():
            if any(w in line for w in ("WARNING", "ERROR", "model_hub", "Traceback", "Error")):
                print("     log", line[:330], flush=True)


def waiting(chat):
    q = s.api(f"sessions/{chat}/queue")
    return q.get("queue") or q.get("messages") or q.get("items") or []


def press_send(what, chat, *words):
    """The refused message waits in the chat ("Waiting for a model"), the later ones behind it. The person presses Send there."""
    before = waiting(chat)
    print("     waiting in the chat:", [(r.get("text"), {k: v for k, v in r.items() if "retry" in k or "reason" in k or "hold" in k or "recover" in k}) for r in before][:4], flush=True)
    if not before:
        return check(what, False, "nothing waits")
    s.api(f"sessions/{chat}/queue/{before[0]['id']}/send-now", {})
    end = time.monotonic() + 60
    while time.monotonic() < end:
        texts = [r.get("text") or "" for r in s.page(chat) if r["author"] != "user"]
        if all(any(w in t for t in texts) for w in words) and not waiting(chat):
            break
        time.sleep(0.5)
    counts = {w: sum(w in t for t in texts) for w in words}
    check(what, all(v == 1 for v in counts.values()) and not waiting(chat), {"answers": counts, "still waiting": len(waiting(chat))})


def custody(when):
    """Only names and sizes: is what the providers are reached with still there?"""
    files = sorted(f"{p.relative_to(s.home)}:{p.stat().st_size}" for p in s.home.rglob("*") if p.is_file() and "model-hub" in str(p) and "/versions/" not in str(p) and "/downloads/" not in str(p))
    print(f"     files {when}:", files[:60], flush=True)
    print(f"     hub {when}:", json.dumps({"enabled": hub().get("enabled"), "agents": {k: {"mode": v.get("mode"), "order": (v.get("sources") or {}).get("order"), "routes": v.get("routes")} for k, v in hub()["agents"].items() if k == "vibey"}})[:900], flush=True)


def intact(when):
    now = row()
    check(f"the provider stands in the settings as it was: {when}", json.dumps(now, sort_keys=True) == KEPT, "" if json.dumps(now, sort_keys=True) == KEPT else now)


def up(venv, name):
    s.venv = str(venv)
    s.vibe("start")
    version = s.until(lambda: s.api("version")["current"], 120, "the service answers")
    print(f"== {name}: {version}", flush=True)


up(RC2, "rc2, with a provider it does not know")
s.until(lambda: s.api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 90, "the engine is up")
check("the Model Hub is on", hub().get("enabled") is True and s.api("models/runtime/status")["runtime"].get("enabled", True), s.api("models/runtime/status")["runtime"])
agents = {a["backend"]: a for a in s.api("models/agents")["agents"]}
aside = agents["vibey"]["sources"].get("set_aside_sources")
check("the Models page names it", [(x["display_name"], x["reason"]) for x in aside or []] == [(NAME, "set_aside")], aside)
check("the other provider is there", [x["display_name"] for x in s.api("models/sources")["sources"]] == ["Tape"], [x["display_name"] for x in s.api("models/sources")["sources"]])
check("a chat on the other provider is answered", "Answer 2" in str(answer(known, 2)))
said = answer(pinned, 3)
check("a chat pinned to it says so by name and does not go elsewhere", NAME in str(said) and "Answer 3" not in str(said), said)
intact("after a start and two messages")
source = s.api("models/sources")["sources"][0]
s.api(f"models/sources/{source['id']}", {"display_name": "Tape, renamed"}, "PATCH")
check("a provider can be renamed", [x["display_name"] for x in s.api("models/sources")["sources"]] == ["Tape, renamed"])
s.api("config", {"language": "zh"})
check("another setting can be saved", json.loads(FILE.read_text())["language"] == "zh")
intact("after two saved settings")
custody("before rc1")
s.stop()
up(RC2 if MODE == "stay" else RC1, "back to " + ("rc2, not rc1" if MODE == "stay" else "rc1"))
time.sleep(15)
try:
    state = s.api("models/runtime/status")["runtime"]
    print("    rc1 says about its Hub:", json.dumps(state)[:400], flush=True)
    print("    rc1, a chat on the known provider:", str(answer(known, 4, 40))[:300], flush=True)
except RuntimeError as e:
    print("    rc1:", str(e)[:300], flush=True)
print("    beside the settings:", sorted(p.name for p in FILE.parent.iterdir()), flush=True)
s.stop()
custody("after rc1")
intact("after rc1 ran")
up(RC2, "up again to rc2")
s.until(lambda: s.api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 90, "the engine is up")
check("the Model Hub is on", hub().get("enabled") is True)
agents = {a["backend"]: a for a in s.api("models/agents")["agents"]}
check("the Models page names it again", [x["display_name"] for x in agents["vibey"]["sources"].get("set_aside_sources") or []] == [NAME])
if MODE == "unknown":
    press_send("up again, one press on Send and the message rc1 refused is answered, once", known, "Answer 4")
asks("the chat on the other provider is answered", known, 5, "Answer 5")
if MODE == "known":
    asks("the other chat is answered", pinned, 6, "Answer 6")
else:
    s.say(pinned, "CASE-M-R6")
    time.sleep(4)
    check("a second message in the pinned chat waits behind the first, nothing is lost", len(waiting(pinned)) == 2, [r.get("text") for r in waiting(pinned)])
fresh = s.new_chat("A chat made after it")
asks("a new chat on the other provider is answered", fresh, 8, "Answer 8")
custody("up again")
s.stop()
# The version that knows the field: the file without it, everything else as it is now.
whole = json.loads(FILE.read_text())
next(r for r in whole["model_hub"]["sources"] if r["id"] == b["id"]).pop("a_field_of_tomorrow", None)
FILE.write_text(json.dumps(whole, ensure_ascii=False, indent=2))
up(RC2, "a version that can read it")
s.until(lambda: s.api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 90, "the engine is up")
if MODE == "known":
    asks("the pinned chat is answered", pinned, 7, "Answer 7")
else:
    press_send("its provider is back, nobody set anything: one press on Send and what waited is answered, once", pinned, "Answer 6")
    asks("and the next message there", pinned, 7, "Answer 7")
s.stop()
print("RESULT", "RED: " + "; ".join(red) if red else "GREEN", flush=True)
os._exit(bool(red))
