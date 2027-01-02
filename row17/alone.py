"""One chat's request is refused every time, everybody else's gets through (trial lead 92347). What does it cost the others, and when does it end?
alone.py WORK VENV MINUTES. Google's own 429 for the OpenCode chat ALONE; a Vibey chat at the same source and model asks every few seconds."""
import gzip
import io
import json
import re
import sys
import threading
import time
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
WORK, VENV, LASTS = Path(sys.argv[1]).resolve(), sys.argv[2], float(sys.argv[3]) * 60
exec(Path("row17/long_wait.py").read_text().split("\nserver = ")[0].replace('"input_tokens": 9', '"input_tokens": 9000'))
MODEL, refused, served = MODELS["vibey"], [], {}  # noqa: F821
began = None


class Alone(Provider):  # noqa: F821
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        self.headers.replace_header("Content-Length", str(len(raw)))
        name = (re.findall(r"WORD-([A-Z]+[0-9])", raw.decode(errors="replace")) or ["-"])[-1]
        if name == "ALONE2":
            refused.append(time.time())
            data = b'{"error": {"code": 429, "message": "Resource has been exhausted (e.g. check quota).", "status": "RESOURCE_EXHAUSTED"}}'
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        served.setdefault(name, time.time())
        line, self.rfile = self.rfile, io.BytesIO(raw)
        try:
            return super().do_POST()
        finally:
            self.rfile = line


class Server(ThreadingHTTPServer):  # noqa: F821
    allow_reuse_address, daemon_threads, block_on_close = True, True, False


server = Server(("127.0.0.1", PORT), Alone)  # noqa: F821
threading.Thread(target=server.serve_forever, daemon=True).start()
s = kit.Service(VENV, WORK)  # noqa: F821
for folder in (WORK / "home", s.home, kit.PROBE):  # noqa: F821
    folder.mkdir(parents=True, exist_ok=True)
s.python(kit.SEED.replace("c.save(", "c.agents.opencode.enabled = True\nc.save(", 1))  # noqa: F821
s.vibe("start")
print("==", s.until(lambda: s.api("version")["current"], 120, "the service answers"), flush=True)
s.until(lambda: {"vibey", "opencode"} <= {each["backend"] for each in s.api("agents")["agents"]}, 90, "the two programs are there")
source = s.until(lambda: s.api("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name="Relay", base_url=f"http://127.0.0.1:{PORT}/v1", key="inert-key"))["source"]["id"], 240, "the source is taken")  # noqa: F821
agents = {each["backend"]: each["name"] for each in s.api("agents")["agents"]}


def chat(name, backend):
    if backend != "vibey":
        s.api(f"models/agents/{backend}/mode", {"mode": "hub"}, "PATCH")
    have = s.api(f"models/agents/{backend}/models")["agent"].get("catalog_models") or []
    if MODEL not in {each.get("id") for each in have}:
        s.api(f"models/agents/{backend}/models", {"baseline": have, "models": [*have, {"id": MODEL, "origin": "manual", **({"native_protocol": "openai_responses"} if backend == "opencode" else {})}]}, "PUT")
    s.until(lambda: s.api(f"models/agents/{backend}/chain?model={MODEL}", {"hops": [{"source_id": source, "model_id": MODEL}]}, "PUT"), 30, f"{name} has its route")
    return s.api("sessions", {"project_id": None, "agent_name": agents[backend], "model": MODEL, "title": name})["id"]


def rows(which):
    try:
        return [(r["author"], r.get("type"), (r.get("text") or "")[:200]) for r in s.page(which)]
    except (OSError, RuntimeError, ValueError, KeyError):
        return []


def letters(n):
    return "".join(chr(65 + n // 26 ** k % 26) for k in (2, 1, 0))


alone, busy, waits, told, number, ended = chat("ALONE", "opencode"), chat("BUSY", "vibey"), [], [], 0, None
for which, name in ((alone, "ALONE1"), (busy, "BUSY1")):
    s.say(which, f"Answer with the word I send, nothing else: WORD-{name}")
    s.until(lambda: any(a != "user" and f"{name}-OK" in t for a, _k, t in rows(which)), 150, f"{name} is answered")
s.say(alone, "Answer with the word I send, nothing else: WORD-ALONE2")
s.until(lambda: refused, 90, "the chat is refused")
began = refused[0]
seen_alone = []
while time.time() - began < LASTS:
    if number % 8 == 0 and number:
        told += [t for a, k, t in rows(busy) if k == "notify"]
        busy = chat("BUSY", "vibey")
    number += 1
    name, at = f"B{letters(number)}1", time.time()
    s.say(busy, f"Answer with the word I send, nothing else: WORD-{name}")
    while name not in served and time.time() - at < 400:
        time.sleep(0.2)
    waits.append((round(at - began), round(served.get(name, at + 999) - at, 1)))
    now = [(k, t) for a, k, t in rows(alone) if a != "user"][1:]
    if now != seen_alone:
        seen_alone = now
        print(f"    {time.time() - began:5.0f} s: the refused chat shows {json.dumps(now, ensure_ascii=False)[:500]}", flush=True)
    time.sleep(8)
told += [t for a, k, t in rows(busy) if k == "notify"]
late = [each for each in waits if each[1] > 5]
print("RESULT refused requests, seconds after the first:", [round(at - began) for at in refused], flush=True)
print(f"RESULT the other chat asked {len(waits)} times; {len(late)} waited over 5 s, {sum(w for _, w in late) / 60:.1f} minutes together, the longest {max(w for _, w in waits)} s", flush=True)
print("RESULT those, (second at which it was said, seconds until the provider had it):", late, flush=True)
print("RESULT what the other chats were told:", told, flush=True)
print("RESULT the last refusal came after", round((refused[-1] - began) / 60), "minutes of", round(LASTS / 60), flush=True)
s.stop()
