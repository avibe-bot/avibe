"""A start at which the engine does not offer the models yet, on an installed package with real programs (gate deputy, 2027-01-03).
slowlist.py WORK VENV SECONDS. The engine's own refusal of a model it has not registered is played at its door: the one place where
the service posts to it is led to a stand-in that answers as the engine does, for SECONDS after a restart. One Source per chat."""
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
WORK, VENV, SECONDS = Path(sys.argv[1]).resolve(), sys.argv[2], int(sys.argv[3])
sys.argv[3] = "1"
exec(Path("row17/long_wait.py").read_text().split("\nserver = ")[0].replace('"input_tokens": 9', '"input_tokens": 9000'))
FLAG, DOOR = Path("/tmp/hold-list-17"), 18979
FLAG.unlink(missing_ok=True)
site = next(Path(VENV).glob("lib/python*/site-packages/vibe/model_hub_runtime"))
with open(site / "client.py", "a") as out:  # Of the package under test only this is added, and the one switch below.
    out.write(f'''

_row17_post = aiohttp.ClientSession.post


def _row17_door(self, url, *args, **kwargs):
    if os.path.exists("{FLAG}") and any(way in str(url) for way in ("/v1/messages", "/v1/responses", "/v1/chat/completions")):
        url = "http://127.0.0.1:{DOOR}" + str(url).split("://", 1)[1].partition("/")[1] + str(url).split("://", 1)[1].partition("/")[2]
    return _row17_post(self, url, *args, **kwargs)


aiohttp.ClientSession.post = _row17_door
''')
if not re.search(r"^import os$", (site / "client.py").read_text(), re.M):
    (site / "client.py").write_text((site / "client.py").read_text().replace("\n_row17_post = ", "\nimport os  # noqa: E402\n_row17_post = "))
text = (site / "supervisor.py").read_text()
assert text.count("SEND_ONLY_WHAT_IS_NEW = True") == 1
(site / "supervisor.py").write_text(text.replace("SEND_ONLY_WHAT_IS_NEW = True", "SEND_ONLY_WHAT_IS_NEW = False"))  # That road does not post.
held = []


class Door(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        held.append((time.time(), body.get("model")))
        words = {"message": f"unknown provider for model {body.get('model')}", "type": "invalid_request_error"}
        if "/messages" in self.path:
            said = {"type": "error", "error": words}
        else:
            said = {"error": {**words, "code": "model_not_found", "param": "model"}}
        data = json.dumps(said).encode()
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


for port, kind in ((PORT, Provider), (DOOR, Door)):  # noqa: F821
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", port), kind).serve_forever, daemon=True).start()  # noqa: F821
s = kit.Service(VENV, WORK)  # noqa: F821
for folder in (WORK / "home", s.home, kit.PROBE):  # noqa: F821
    folder.mkdir(parents=True, exist_ok=True)
s.python(kit.SEED.replace("c.save(", "c.agents.claude.enabled = c.agents.codex.enabled = c.agents.opencode.enabled = True\nc.save(", 1))  # noqa: F821
s.vibe("start")
print("==", s.until(lambda: s.api("version")["current"], 120, "the service answers"), SECONDS, flush=True)
s.until(lambda: {"vibey", "claude", "codex", "opencode"} <= {each["backend"] for each in s.api("agents")["agents"]}, 90, "the four programs are there")
sources = {}
for label, protocol, url in (("Claude-Relay", "anthropic", ""), ("GPT-Relay", "openai_responses", "/v1")):
    sources[label] = s.until(lambda: s.api("models/sources", dict(kind="api_key", vendor="custom", protocol=protocol, display_name=label, base_url=f"http://127.0.0.1:{PORT}{url}", key=f"inert-{protocol}"))["source"]["id"], 240, f"{label} is taken")  # noqa: F821
agents, chats = {each["backend"]: each["name"] for each in s.api("agents")["agents"]}, {}
PROGRAMS = {"CLAUDE": ("claude", "Claude-Relay"), "CODEX": ("codex", "GPT-Relay"), "OPENCODE": ("opencode", "GPT-Relay"), "VIBEY": ("vibey", "GPT-Relay")}
for name, (backend, label) in PROGRAMS.items():
    model = MODELS[backend]  # noqa: F821
    if backend != "vibey":
        s.api(f"models/agents/{backend}/mode", {"mode": "hub"}, "PATCH")
    have = s.api(f"models/agents/{backend}/models")["agent"].get("catalog_models") or []
    if model not in {each.get("id") for each in have}:
        s.api(f"models/agents/{backend}/models", {"baseline": have, "models": [*have, {"id": model, "origin": "manual", **({"native_protocol": "openai_responses"} if backend == "opencode" else {})}]}, "PUT")
    s.until(lambda: s.api(f"models/agents/{backend}/chain?model={model}", {"hops": [{"source_id": sources[label], "model_id": model}]}, "PUT"), 30, f"{name} has its route")
    chats[name] = s.api("sessions", {"project_id": None, "agent_name": agents[backend], "model": model, "title": name})["id"]


def rows(name):
    try:
        return [(r["author"], r.get("type"), (r.get("text") or "")[:300]) for r in s.page(chats[name])]
    except (OSError, RuntimeError, ValueError, KeyError):
        return []


def answers(name, number):
    return sum(author != "user" and f"{name}{number}-OK" in text for author, _kind, text in rows(name))


def check(ok, what, *names):
    must(ok, what)  # noqa: F821
    if not ok:
        for name in names:
            print(f"       {name}:", json.dumps(rows(name), ensure_ascii=False)[:1200], flush=True)


for name in chats:
    s.say(chats[name], f"Answer with the word I send, nothing else: WORD-{name}1")
for name in chats:
    s.until(lambda: answers(name, 1), 150, f"{name} answers")
def process():
    return json.loads(s.vibe("status")).get("service_pid")


FLAG.touch()
old = process()
s.vibe("restart")  # It comes back while the old one still answers. Words said to that one are cut, which is another scene.
s.until(lambda: process() not in (None, old), 180, "the old service has gone")
s.until(lambda: s.api("version")["current"], 120, "the service answers again")
s.until(lambda: s.api("agents")["agents"], 60, "its Agents are there")
print(f"    restarted: process {old} -> {process()}", flush=True)
began = time.time()
held.clear()
for name in chats:
    s.say(chats[name], f"Answer with the word I send, nothing else: WORD-{name}2")
time.sleep(SECONDS)
FLAG.unlink()
back = time.time()
print(f"    the engine offers its models {back - began:.0f} s after the messages; it refused {len(held)} requests at {[round(at - began) for at, _ in held][:40]}", flush=True)
check(len({model for _at, model in held}) >= 2 and len(held) >= 4, "every chat met the refusal")
done = {}
while time.time() - back < 420 and len(done) < 4:
    for name in chats:
        if name not in done and answers(name, 2):
            done[name] = round(time.time() - back)
    time.sleep(2)
print("RESULT answered by themselves, seconds after that:", done, flush=True)
time.sleep(20)
for name in chats:
    said = [text for author, kind, text in rows(name) if author == "agent" and kind != "result"]
    check(answers(name, 2) == 1, f"{name} has its one answer", name)
    check(not any(re.search("does not offer|doesn't list|another model", each) for each in said), f"{name} is not told that its model is missing", name)
    check(len(said) <= 1, f"{name} was told at most once: {said}", name)
if bad:  # noqa: F821
    print(s.tail(60), flush=True)
s.stop()
print("RED: " + "; ".join(bad) if bad else "ALL GREEN", flush=True)  # noqa: F821
sys.exit(bool(bad))  # noqa: F821
