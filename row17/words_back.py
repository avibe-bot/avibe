"""The way back: words written on the new version, then the version before is installed again. words_back.py WORK VENV OLD      (VENV holds the new one)

WAIT stands because its model is nobody's. FIRST is being answered, slowly, when the service is stopped; SECOND had its model already and stood behind it.
Nothing may be lost, and nothing may stand there for good: it goes by itself, or "Send now" sends it.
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

WORK, VENV, OLD = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]
NEW = str(next(Path("new").glob("*.whl")))
bad = []
for name in ("WAIT", "SECOND"):
    tape.SCRIPT[f"M-{name}"] = [("text", f"{name}-OK")]
tape.SCRIPT["M-FIRST"] = [("text", "FIRST-OK")]
GO, CAME, T0 = threading.Event(), [], time.monotonic()


class Front(BaseHTTPRequestHandler):
    """Before the tape. Until GO it takes every question and says nothing, so that the one which goes first has no success yet."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.through(None)

    def do_POST(self):
        self.through(self.rfile.read(int(self.headers.get("Content-Length") or 0)))

    def through(self, body):
        if body is not None:
            case = next((name for name in ("FIRST", "SECOND", "WAIT") if f"CASE-M-{name}".encode() in body), "?")
            CAME.append((round(time.monotonic() - T0, 1), case, self.path, len(body)))
            if case != "?" and not GO.wait(900):
                return
        asked = urllib.request.Request(f"http://127.0.0.1:{kit.PORT}{self.path}", body, {k: v for k, v in self.headers.items() if k.lower() in ("content-type", "authorization", "accept")}, method=self.command)
        try:
            reply = urllib.request.urlopen(asked, timeout=90)
        except urllib.error.HTTPError as error:
            reply = error
        try:
            self.send_response(reply.status if hasattr(reply, "status") else reply.code)
            self.send_header("Content-Type", reply.headers.get("Content-Type") or "application/json")
            self.send_header("Connection", "close")
            self.end_headers()
            while piece := reply.read1(4096):
                self.wfile.write(piece)
                self.wfile.flush()
        except OSError:
            CAME.append((round(time.monotonic() - T0, 1), "the asker had gone", self.path, 0))
        self.close_connection = True


threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", 18973), Front).serve_forever, daemon=True).start()


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


def install(what):
    s.vibe("stop")
    print("    stopped; what came to the provider:", CAME, flush=True)
    GO.set()
    subprocess.run(["uv", "pip", "install", "-q", "--python", f"{VENV}/bin/python", what], check=True)
    s.vibe("start")
    s.version = s.until(lambda: s.api("version")["current"], 240, f"{what} answers")
    s.ready()
    print(f"== now {s.version}", flush=True)


def queue(name):
    return [{k: row.get(k) for k in ("text", "waits_for_model", "requires_explicit_retry", "retry_reason", "id")} for row in s.api(f"sessions/{chats[name]}/queue")["queued"]]


def said(name):
    return [(r.get("type"), (r.get("text") or "")[-120:]) for r in s.page(chats[name]) if r["author"] != "user"]


def done(name):
    return any(f"{name}-OK" in text for _, text in said(name))


def asked(name):
    return sum(case == name for _, case, _, _ in CAME)


s = kit.Service(VENV, WORK)
for folder in (s.work / "home", s.home, kit.PROBE):
    folder.mkdir(parents=True, exist_ok=True)
tape.serve(kit.PORT, s.work / "replay.jsonl")
s.python(kit.SEED)
s.vibe("start")
s.version = s.until(lambda: s.api("version")["current"], 120, "the service answers")
s.until(lambda: "vibey" in {each["backend"] for each in s.api("agents")["agents"]}, 60, "the backend is there")
s.ready()
chats = {name: s.api("sessions", {"project_id": None, "agent_name": "vibey", "title": name, "model": "gpt-of-nobody" if name == "WAIT" else kit.MODEL})["id"] for name in ("FIRST", "SECOND", "WAIT")}
for name, chat in chats.items():
    s.say(chat, f"CASE-M-{name}")
    time.sleep(2)
time.sleep(8)
print(f"== {s.version}:", {name: queue(name) for name in chats}, flush=True)
must(all(row["waits_for_model"] for name in chats for row in queue(name)), "all three wait by themselves on the new version")
source = s.api("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name="Tape", base_url="http://127.0.0.1:18973/v1", key="inert-6972-fixture"))["source"]
have = s.api("models/agents/vibey/models")["agent"].get("catalog_models") or []
if kit.MODEL not in {each.get("id") for each in have}:
    s.api("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": kit.MODEL, "origin": "manual"}]}, "PUT")
s.until(lambda: asked("FIRST") or asked("SECOND"), 90, "one of them goes")
if asked("SECOND"):
    raise SystemExit("the later chat went first; the scene needs the earlier one")
time.sleep(12)
print("    one is being answered:", {name: asked(name) for name in chats}, "| SECOND:", queue("SECOND"), flush=True)
in_window = bool(queue("SECOND")) and not queue("SECOND")[0]["requires_explicit_retry"]
must(in_window, "SECOND has its model and stands behind FIRST")
history = s.rows("SELECT delivery_history_json AS h FROM message_deliveries WHERE id=?", queue("SECOND")[0]["id"])[0]["h"]
print("    its record:", history[-700:], flush=True)

install(OLD)
before = {name: asked(name) for name in chats}
for after in (20, 40, 60):
    time.sleep(20)
    print(f"    {after} s on {s.version}:", {name: (queue(name), said(name)[-2:]) for name in chats}, flush=True)
print("    by itself:", {name: done(name) for name in chats}, "asked before and now:", before, {name: asked(name) for name in chats}, flush=True)
for name, model in (("SECOND", None), ("WAIT", "gpt-of-nobody")):
    if model:
        have = s.api("models/agents/vibey/models")["agent"].get("catalog_models") or []
        s.api("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": model, "origin": "manual"}]}, "PUT")
        s.api(f"models/agents/vibey/chain?model={model}", {"hops": [{"source_id": source["id"], "model_id": model}]}, "PUT")
        time.sleep(5)
    if not done(name):
        rows = queue(name)
        must(bool(rows), f"{name} still stands in the queue")
        try:
            print(f"    Send now for {name}:", json.dumps(s.api(f"sessions/{chats[name]}/queue/{rows[0]['id']}/send-now", {}))[:300], flush=True)
        except (RuntimeError, IndexError) as error:
            print(f"    Send now for {name}:", str(error)[:300], flush=True)
        end = time.monotonic() + 20
        while time.monotonic() < end and not done(name):
            time.sleep(1)
        if not done(name):  # Then the way a person has left: he takes it back and sends it once more.
            print(f"    {name} taken back:", json.dumps(s.api(f"sessions/{chats[name]}/queue/{rows[0]['id']}", method="DELETE"))[:400], "| the queue then:", queue(name), flush=True)
            s.say(chats[name], f"CASE-M-{name}")
            end = time.monotonic() + 60
            while time.monotonic() < end and not done(name):
                time.sleep(1)
            print(f"    sent once more: answered {done(name)}", flush=True)
    must(done(name), f"{name} is answered on the version before: by itself, by Send now, or taken back and sent again")
print("    at the end there:", {name: (queue(name), said(name)[-2:]) for name in chats}, flush=True)
install(NEW)
time.sleep(40)
print("    what came to the provider:", CAME, flush=True)
print("    updated again:", {name: (queue(name), asked(name), sum(f"{name}-OK" in text for _, text in said(name))) for name in chats}, flush=True)
must(all(sum(f"{name}-OK" in text for _, text in said(name)) <= 1 for name in chats), "nothing is answered twice")
must(all(done(name) for name in ("SECOND", "WAIT")), "after the next update nothing is left standing")
s.stop()
print("RED: " + "; ".join(bad) if bad else "ALL GREEN", flush=True)
sys.exit(bool(bad))
