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
mine["a_field_of_tomorrow"] = {"kept": ["as", "it", "is"]}
FILE.write_text(json.dumps(whole, ensure_ascii=False, indent=2))
KEPT = json.dumps(mine, sort_keys=True)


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
s.stop()
up(RC1, "back to rc1")
time.sleep(15)
try:
    state = s.api("models/runtime/status")["runtime"]
    print("    rc1 says about its Hub:", json.dumps(state)[:400], flush=True)
    print("    rc1, a chat on the known provider:", str(answer(known, 4, 40))[:300], flush=True)
except RuntimeError as e:
    print("    rc1:", str(e)[:300], flush=True)
print("    beside the settings:", sorted(p.name for p in FILE.parent.iterdir()), flush=True)
s.stop()
intact("after rc1 ran")
up(RC2, "up again to rc2")
s.until(lambda: s.api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 90, "the engine is up")
check("the Model Hub is on", hub().get("enabled") is True)
agents = {a["backend"]: a for a in s.api("models/agents")["agents"]}
check("the Models page names it again", [x["display_name"] for x in agents["vibey"]["sources"].get("set_aside_sources") or []] == [NAME])
check("the chat on the other provider is answered", "Answer 5" in str(answer(known, 5)))
check("the pinned chat still says so", NAME in str(answer(pinned, 6)))
s.stop()
# The version that knows the field: the file without it, everything else as it is now.
whole = json.loads(FILE.read_text())
next(r for r in whole["model_hub"]["sources"] if r["id"] == b["id"]).pop("a_field_of_tomorrow", None)
FILE.write_text(json.dumps(whole, ensure_ascii=False, indent=2))
up(RC2, "a version that can read it")
s.until(lambda: s.api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 90, "the engine is up")
check("the pinned chat is answered by its provider again, nobody set anything", "Answer 7" in str(answer(pinned, 7)))
s.stop()
print("RESULT", "RED: " + "; ".join(red) if red else "GREEN", flush=True)
os._exit(bool(red))
