"""The rest of _tmp/scenes/words-before-a-model.md. words_more.py WORK VENV NEW_WHEEL     (VENV holds the published 3.3.0)

Words written on 3.3.0 keep "Send now" over the update; a key that is refused and a model of another kind start nothing; a key with a small
limit: everybody is answered once in the end; "Send now" pressed in the moment in which it goes by itself.
"""
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
import kit  # noqa: E402
import tape  # noqa: E402

WORK, VENV, WHEEL = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]
bad = []
for name in ("OLD", "BEHIND", "N1", "N2", "N3", "N4", "PIN", "RACE", "OFF"):
    tape.SCRIPT[f"M-{name}"] = [("text", f"{name}-OK")]


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


PASSED, REFUSED, LIMIT, EVERY = [], [], 2, 12


class Front(BaseHTTPRequestHandler):
    """Before the tape: two questions in twelve seconds, every one more is refused with a 429. On the other port every key is refused."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def answer(self, status, body, **head):
        data = json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", "Content-Length": str(len(data)), **head}.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.through(None)

    def do_POST(self):
        self.through(self.rfile.read(int(self.headers.get("Content-Length") or 0)))

    def through(self, body):
        if self.server.server_port == 18974:
            return self.answer(401, {"error": {"message": "Incorrect API key provided.", "type": "invalid_request_error", "code": "invalid_api_key"}})
        if body is not None:
            now = time.monotonic()
            if sum(now - each < EVERY for each in PASSED) >= LIMIT:
                REFUSED.append(now)
                return self.answer(429, {"error": {"message": "Rate limit reached for requests", "type": "requests", "code": "rate_limit_exceeded"}}, Retry_After="10")
            PASSED.append(now)
        asked = urllib.request.Request(f"http://127.0.0.1:{kit.PORT}{self.path}", body, {k: v for k, v in self.headers.items() if k.lower() in ("content-type", "authorization", "accept")}, method=self.command)
        try:
            reply = urllib.request.urlopen(asked, timeout=90)
        except urllib.error.HTTPError as error:
            reply = error
        self.send_response(reply.status if hasattr(reply, "status") else reply.code)
        self.send_header("Content-Type", reply.headers.get("Content-Type") or "application/json")
        self.send_header("Connection", "close")
        self.end_headers()
        while piece := reply.read1(4096):
            self.wfile.write(piece)
            self.wfile.flush()
        self.close_connection = True


for port in (18973, 18974):
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", port), Front).serve_forever, daemon=True).start()

s = kit.Service(VENV, WORK)
for folder in (s.work / "home", s.home, kit.PROBE):
    folder.mkdir(parents=True, exist_ok=True)
tape.serve(kit.PORT, s.work / "replay.jsonl")
s.python(kit.SEED)
s.vibe("start")
s.version = s.until(lambda: s.api("version")["current"], 120, "the service answers")
s.until(lambda: "vibey" in {each["backend"] for each in s.api("agents")["agents"]}, 60, "the backend is there")


def new_chat(name, **more):
    return s.api("sessions", {"project_id": None, "agent_name": "vibey", "title": name, **more})["id"]


def queue(chat):
    return [((row.get("text") or "")[:20], row.get("waits_for_model"), row.get("requires_explicit_retry"), row["id"]) for row in s.api(f"sessions/{chat}/queue")["queued"]]


def said(chat):
    return [(r.get("text") or "").strip() for r in s.page(chat) if r["author"] != "user" and "-OK" in (r.get("text") or "")]


old = new_chat("Old")
s.say(old, "CASE-M-OLD")
time.sleep(12)
print(f"== {s.version}: {queue(old)}", flush=True)
must([row[1:3] for row in queue(old)] == [(None, True)], "on the version before his words stand with Send now")
s.vibe("stop")
subprocess.run(["uv", "pip", "install", "-q", "--python", f"{VENV}/bin/python", WHEEL], check=True)
s.vibe("start")
s.version = s.until(lambda: s.api("version")["current"], 180, "the new version answers")
s.ready()
print(f"== {s.version}: {queue(old)}", flush=True)
chats = {f"N{n}": new_chat(f"New {n}") for n in range(1, 5)}
for name, chat in chats.items():
    s.say(chat, f"CASE-M-{name}")
race = new_chat("Race")
s.say(race, "CASE-M-RACE")
time.sleep(12)
must(all([row[1:3] for row in queue(chat)] == [(True, True)] for chat in (*chats.values(), race)), "what he writes now waits by itself")


def provider(port, name):
    try:
        return s.api("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name=name, base_url=f"http://127.0.0.1:{port}/v1", key="inert-6972-fixture"))["source"]
    except RuntimeError as error:
        print(f"    {name}: {str(error)[-170:]}", flush=True)


def can(model, source):
    have = s.api("models/agents/vibey/models")["agent"].get("catalog_models") or []
    if model not in {each.get("id") for each in have}:
        s.api("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": model, "origin": "manual"}]}, "PUT")
    s.api(f"models/agents/vibey/chain?model={model}", {"hops": [{"source_id": source["id"], "model_id": model}]}, "PUT")


refused = provider(18974, "A key that is refused")
time.sleep(15)
print("    the source with the refused key:", refused and refused.get("state"), flush=True)
everybody = [*chats.values(), race]
must(not any(said(chat) for chat in everybody) and all(queue(chat) for chat in everybody), "a key that is refused starts nothing, all still wait")

good = provider(18973, "A small limit")
can(kit.MODEL, good)
there = time.monotonic()
try:
    print("    Send now in that moment:", s.api(f"sessions/{race}/queue/{queue(race)[0][3]}/send-now", {}), flush=True)
except (RuntimeError, IndexError) as error:
    print("    Send now in that moment:", str(error)[:200], flush=True)
when = {}
while time.monotonic() - there < 240 and len(when) < 5:
    for name, chat in {**chats, "RACE": race}.items():
        if said(chat):
            when.setdefault(name, round(time.monotonic() - there, 1))
    time.sleep(0.5)
time.sleep(25)
print(f"    answered: {when}; the provider let {len(PASSED)} through and refused {len(REFUSED)}", flush=True)
answers = {name: said(chat) for name, chat in {**chats, "RACE": race}.items()}
must(answers == {name: [f"{name}-OK"] for name in answers}, f"each chat is answered once, by itself: {answers}")
others = {name: [(r.get("text") or "")[:160] for r in s.page(chat) if r["author"] != "user" and "-OK" not in (r.get("text") or "") and "no model provider" not in (r.get("text") or "")] for name, chat in {**chats, "RACE": race}.items()}
must(not any(others.values()), f"and reads of no fault: {others}")
must(not said(old) and [row[1:3] for row in queue(old)] == [(None, True)], f"his words from the version before still wait for Send now: {queue(old)}")
time.sleep(13)
print("    Send now:", s.api(f"sessions/{old}/queue/{queue(old)[0][3]}/send-now", {}), flush=True)
s.until(lambda: said(old), 90, "the old words are answered after Send now")
must(said(old) == ["OLD-OK"], "and go once he presses it")
# The Hub is switched off while its source stands there. It must not be tried, and told, every few seconds.
s.api("models/runtime/stop", {})
time.sleep(4)
off = new_chat("Off")
s.say(off, "CASE-M-OFF")
time.sleep(90)
told = [(r.get("type"), (r.get("text") or "")[:170]) for r in s.page(off) if r["author"] != "user"]
turns = s.rows("SELECT count(*) AS n FROM session_turns WHERE session_id=?", off)[0]["n"]
print("    the Hub is off for 90 s:", queue(off), told, turns, "Turns", flush=True)
must(len(told) <= 2 and turns <= 2 and [row[1:3] for row in queue(off)] == [(True, True)], "with the Hub switched off he is told once, and his words wait")
s.api("models/runtime/start", {})
s.until(lambda: said(off), 150, "his words go once the Hub is on again")
must(said(off) == ["OFF-OK"], "and go by themselves once it is on again")
pinned = new_chat("Pinned", model="gpt-of-nobody")
s.say(pinned, "CASE-M-PIN")
time.sleep(20)
print("    a chat pinned to a model nobody has:", queue(pinned), [(r.get("type"), (r.get("text") or "")[:200]) for r in s.page(pinned) if r["author"] != "user"], flush=True)
must(not said(pinned), "a chat that wants another model is not answered by this one")
can("gpt-of-nobody", good)
s.until(lambda: said(pinned), 120, "the pinned chat is answered once its model is there")
must(said(pinned) == ["PIN-OK"], "and goes by itself once its own model is there")
s.stop()
print("RED: " + "; ".join(bad) if bad else "ALL GREEN", flush=True)
sys.exit(bool(bad))
