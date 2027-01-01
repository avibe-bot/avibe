"""Nobody has chosen a model anywhere. He writes to the partner and in a chat, then adds his first key, and nothing else. words_key_only.py WORK VENV"""
import json
import sys
import time
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
import kit  # noqa: E402
import tape  # noqa: E402

WORK, VENV = Path(sys.argv[1]).resolve(), sys.argv[2]
for name in ("K1", "K2"):
    tape.SCRIPT[f"M-{name}"] = [("text", f"{name}-OK")]
s = kit.Service(VENV, WORK)
for folder in (s.work / "home", s.home, kit.PROBE):
    folder.mkdir(parents=True, exist_ok=True)
tape.serve(kit.PORT, s.work / "replay.jsonl")
s.python(kit.SEED)
s.vibe("start")
s.until(lambda: s.api("version")["current"], 120, "the service answers")
s.until(lambda: "vibey" in {each["backend"] for each in s.api("agents")["agents"]}, 60, "the backend is there")


def agents():
    return [(each.get("name"), each.get("backend"), each.get("model")) for each in s.api("agents")["agents"] if each.get("backend") == "vibey"]


def queue(chat):
    return [((row.get("text") or "")[:20], row.get("waits_for_model")) for row in s.api(f"sessions/{chat}/queue")["queued"]]


def said(chat):
    return [(r.get("type"), (r.get("text") or "")[:200]) for r in s.page(chat) if r["author"] != "user"]


bots = s.api("bots")
print("    the partners:", json.dumps(bots, ensure_ascii=False)[:500], flush=True)
main = next((each.get("session_id") for each in (bots.get("bots") or []) if each.get("handle") == "main"), None)
chat = s.api("sessions", {"project_id": None, "agent_name": "vibey", "title": "Key only"})["id"]
where = {"a chat": (chat, "K1"), **({"the partner": (main, "K2")} if main else {})}
for sid, case in where.values():
    s.say(sid, f"CASE-M-{case}")
time.sleep(10)
print("    before the key:", agents(), {name: (queue(sid), said(sid)) for name, (sid, _) in where.items()}, flush=True)
for vendor, more in (("custom", {"protocol": "openai_responses", "base_url": f"http://127.0.0.1:{kit.PORT}/v1"}),):
    got = s.api("models/sources", dict(kind="api_key", vendor=vendor, display_name="Tape", key="inert-6972-fixture", **more))
    print("    the key is taken; its models:", [m.get("id") for m in (got["source"].get("models") or [])][:8], flush=True)
there, when = time.monotonic(), {}
while time.monotonic() - there < 90 and len(when) < len(where):
    for name, (sid, case) in where.items():
        if any(f"{case}-OK" in text for _, text in said(sid)):
            when.setdefault(name, round(time.monotonic() - there, 1))
    time.sleep(0.5)
print("    Vibey's models by itself:", [m.get("id") for m in s.api("models/agents/vibey/models")["agent"].get("catalog_models") or []][:8], "the Agents:", agents(), flush=True)
print("    answered after:", when, "| still waiting:", {name: queue(sid) for name, (sid, _) in where.items() if queue(sid)}, flush=True)
ok = len(when) == len(where)
print(("ok  " if ok else "BAD ") + "with the key alone, nothing chosen by hand, his words go", flush=True)
# The Hub is switched off while its source stands there. It must not be tried, and told, every few seconds.
tape.SCRIPT["M-OFF"] = [("text", "OFF-OK")]
s.stop()
settings = s.home / "config/config.json"
saved = json.loads(settings.read_text())
saved["model_hub"]["enabled"] = False  # A Hub that is in use cannot be switched off on the page. An older setting can say so.
settings.write_text(json.dumps(saved))
s.vibe("start")
s.until(lambda: s.api("version")["current"], 120, "the service answers again")
time.sleep(8)
print("    switched off:", s.api("models/runtime/status")["runtime"].get("enabled"), flush=True)
off = s.api("sessions", {"project_id": None, "agent_name": "vibey", "title": "Off"})["id"]
s.say(off, "CASE-M-OFF")
began = time.monotonic()
while time.monotonic() - began < 125:
    time.sleep(25)
    turns = s.rows("SELECT count(*) AS n FROM session_turns WHERE session_id=?", off)[0]["n"]
    print(f"    off for {time.monotonic() - began:.0f} s: {len(said(off))} notice(s), {turns} Turn(s), waiting {queue(off)}", flush=True)
print("    he reads:", said(off), flush=True)
calm = len(said(off)) == 1 and turns == 1 and queue(off) == [("CASE-M-OFF", True)]
print(("ok  " if calm else "BAD ") + "with the Hub switched off for two minutes he is told once, and his words wait", flush=True)
s.api("models/runtime/start", {})
began = time.monotonic()
s.until(lambda: any("OFF-OK" in text for _, text in said(off)), 200, "his words go once the Hub is on again")
print(f"ok  and go by themselves {time.monotonic() - began:.1f} s after it is switched on again", flush=True)
ok = ok and calm
s.stop()
print("ALL GREEN" if ok else "RED", flush=True)
sys.exit(not ok)
