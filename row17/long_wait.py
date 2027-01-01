"""How long do Claude Code, Codex, OpenCode and Vibey wait for an engine that does not start, and what stands in the chat then?
long_wait.py WORK VENV MINUTES. The engine only fails; the time is the real one, only the tries come sooner. The provider is ours.
With "first": a new machine that cannot fetch its first engine; it comes only after MINUTES."""
import json
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
import fake_engine  # noqa: E402
import kit  # noqa: E402

WORK, VENV, MINUTES = Path(sys.argv[1]).resolve(), sys.argv[2], float(sys.argv[3])
STATE, PORT, SEEN, bad = WORK / "engine", 18973, [], []
MODELS = {"claude": "claude-sonnet-4-6", "codex": "gpt-6.3-astra", "opencode": "gpt-6.3-astra", "vibey": "gpt-6.3-astra"}


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


class Provider(BaseHTTPRequestHandler):
    """Says back the word it was asked for, in both formats."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def send(self, kind, data):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.send("application/json", json.dumps({"object": "list", "data": [{"id": each, "object": "model", "type": "model", "display_name": each} for each in sorted(set(MODELS.values()))], "has_more": False}).encode())

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode(errors="replace")
        if "count_tokens" in self.path:
            return self.send("application/json", b'{"input_tokens": 9}')
        asked = re.findall(r"WORD-([A-Z]+[0-9])", body)
        word = f"{asked[-1]}-OK" if asked else "fine"
        SEEN.append((time.time(), self.path, word))
        stream = json.loads(body or "{}").get("stream")
        if self.path.split("?")[0].endswith("/messages"):
            message = {"id": "msg_1", "type": "message", "role": "assistant", "model": MODELS["claude"], "stop_reason": None, "stop_sequence": None, "content": [], "usage": {"input_tokens": 9, "output_tokens": 1}}
            if not stream:
                return self.send("application/json", json.dumps({**message, "stop_reason": "end_turn", "content": [{"type": "text", "text": word}]}).encode())
            events = [("message_start", {"message": message}), ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
                      ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": word}}), ("content_block_stop", {"index": 0}),
                      ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 3}}), ("message_stop", {})]
        else:
            part = {"type": "output_text", "text": word, "annotations": []}
            item = {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed", "content": [part]}
            reply = {"id": "resp_1", "object": "response", "created_at": 1, "status": "in_progress", "model": MODELS["codex"], "output": [], "usage": None}
            done = {**reply, "status": "completed", "output": [item], "usage": {"input_tokens": 9, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 12}}
            if not stream:
                return self.send("application/json", json.dumps(done).encode())
            at = {"output_index": 0, "item_id": "msg_1", "content_index": 0}
            events = [("response.created", {"response": reply}), ("response.output_item.added", {"output_index": 0, "item": {**item, "status": "in_progress", "content": []}}),
                      ("response.content_part.added", {**at, "part": {**part, "text": ""}}), ("response.output_text.delta", {**at, "delta": word}), ("response.output_text.done", {**at, "text": word}),
                      ("response.content_part.done", {**at, "part": part}), ("response.output_item.done", {"output_index": 0, "item": item}), ("response.completed", {"response": done})]
        self.send("text/event-stream", "".join(f"event: {kind}\ndata: {json.dumps({'type': kind, 'sequence_number': n, **data})}\n\n" for n, (kind, data) in enumerate(events)).encode())


server = ThreadingHTTPServer(("127.0.0.1", PORT), Provider)
threading.Thread(target=server.serve_forever, daemon=True).start()
FIRST, LEAVES = "first" in sys.argv, "leaves" in sys.argv  # "leaves": after a minute he takes Claude Code off the Hub.
cached, packed = fake_engine.wrap(VENV, STATE, True)
if FIRST:
    subprocess.run(["sudo", "tee", "-a", "/etc/hosts"], input=b"127.0.0.1 github.com\n127.0.0.1 dl.avibe.bot\n", stdout=subprocess.DEVNULL, check=True)
    for host in ("github.com", "dl.avibe.bot"):
        must(subprocess.run(["curl", "-sS", "-m", "5", f"https://{host}/", "-o", "/dev/null"], capture_output=True).returncode != 0, f"{host} does not answer here")
if "trace" in sys.argv:  # Why a request gives up. The product hides it, for it may carry what a provider said.
    hub = next(Path(VENV).glob("lib/python*/site-packages/core/handlers/model_hub/service.py"))
    text, at = hub.read_text(), "                    projection = exc.turn_outcome\n                    if (\n"
    assert text.count(at) == 1
    text = text.replace(at, '                    logger.warning("GIVES UP backend=%s code=%s status=%s sent=%s again=%s data=%s", kwargs.get("backend"), exc.code, exc.status, pending.sent, started_again, exc.data, exc_info=True)\n' + at)
    down = '            raise ModelHubError(code, status=503, local_error_detail=local_error_detail(exc)) from None\n'
    assert text.count(down) == 1
    hub.write_text(text.replace(down, '            logger.warning("DOWN %r reason=%s", exc, getattr(exc, "reason", None), exc_info=True)\n' + down))
inside = next((each.split("=")[1] for each in sys.argv if each.startswith("inside=")), None)
only = next((each.split("=")[1] for each in sys.argv if each.startswith("only=")), None)
if inside:  # How a request of Claude Code ends at our limit: every request, the limit, the ending.
    hub = next(Path(VENV).glob("lib/python*/site-packages/core/handlers/model_hub"))
    for name, changes in {
        "retry.py": {"ENGINE_WAIT_INSIDE_CLAUDE_SECONDS = 1200.0": f"ENGINE_WAIT_INSIDE_CLAUDE_SECONDS = {inside}.0"},
        "service.py": {
            "        started_again, busy_since = False, None\n": "        started_again, busy_since = False, None\n        logger.warning('ASKS backend=%s stream=%s', kwargs.get('backend'), kwargs.get('stream'))\n",
            "                if until is not None and self.recovery.monotonic() >= until:\n": "                if until is not None and self.recovery.monotonic() >= until:\n                    logger.warning('LIMIT reached')\n",
        },
        "turn_gateway.py": {"        committed = execution.stream_response\n        if committed is None or response is committed:\n": "        committed = execution.stream_response\n        logger.warning('ENDS committed=%s status=%s ending=%s', committed is not None, response.status, response.get(_LOCAL_ENDING))\n        if committed is None or response is committed:\n"},
    }.items():
        text = (hub / name).read_text()
        for old, new in changes.items():
            assert text.count(old) == 1, old
            text = text.replace(old, new)
        (hub / name).write_text(text)
s = kit.Service(VENV, WORK)
for folder in (WORK / "home", s.home, kit.PROBE):
    folder.mkdir(parents=True, exist_ok=True)
(STATE / "mode").write_text("runs")
s.python(kit.SEED.replace("c.save(", "c.agents.claude.enabled = c.agents.codex.enabled = c.agents.opencode.enabled = True\nc.save(", 1))
runtime = Path(s.python("from vibe.model_hub_runtime.installer import EngineRuntimeManager as M; print(M().runtime_dir)").strip().splitlines()[-1])
(runtime / "downloads").mkdir(parents=True, exist_ok=True)
if not FIRST:
    (runtime / "downloads" / cached).write_bytes(packed)
s.vibe("start")
print("==", s.until(lambda: s.api("version")["current"], 120, "the service answers"), flush=True)
s.until(lambda: {"vibey", "claude", "codex", "opencode"} <= {each["backend"] for each in s.api("agents")["agents"]}, 90, "the four programs are there")
print("    Agents:", [(each["name"], each["backend"]) for each in s.api("agents")["agents"]], flush=True)
sources = {}
for protocol, url in (("anthropic", f"http://127.0.0.1:{PORT}"), ("openai_responses", f"http://127.0.0.1:{PORT}/v1")):
    sources[protocol] = s.until(lambda: s.api("models/sources", dict(kind="api_key", vendor="custom", protocol=protocol, display_name=protocol, base_url=url, key=f"inert-6972-{protocol}"))["source"]["id"], 120, f"the {protocol} provider is taken")
chats, late = {}, {}
for backend, model in MODELS.items():
    if only and backend != only:
        continue
    agent = next((each["name"] for each in s.api("agents")["agents"] if each["backend"] == backend), None)
    if agent is None:
        print(f"    no {backend} here", flush=True)
        continue
    if backend != "vibey":
        try:
            s.api(f"models/agents/{backend}/mode", {"mode": "hub"}, "PATCH")
        except RuntimeError as error:
            print(f"    {backend} to the Model Hub:", str(error)[:300], flush=True)
    have = s.api(f"models/agents/{backend}/models")["agent"].get("catalog_models") or []
    if model not in {each.get("id") for each in have}:
        s.api(f"models/agents/{backend}/models", {"baseline": have, "models": [*have, {"id": model, "origin": "manual", **({"native_protocol": "openai_responses"} if backend == "opencode" else {})}]}, "PUT")
    s.api(f"models/agents/{backend}/chain?model={model}", {"hops": [{"source_id": sources["anthropic" if backend == "claude" else "openai_responses"], "model_id": model}]}, "PUT")
    chats[backend], late[backend] = (s.api("sessions", {"project_id": None, "agent_name": agent, "model": model, "title": title})["id"] for title in (backend, backend + " late"))


def page(chat):
    try:
        return s.page(chat)
    except (OSError, RuntimeError, ValueError, KeyError):
        return []


def rows(backend):
    try:
        return [(r["author"], r.get("type"), (r.get("text") or "")[:260]) for r in s.page(chats.get(backend) or backend)]
    except (OSError, RuntimeError, ValueError, KeyError):
        return []


def answers(backend, word):
    return sum(author != "user" and word in text for author, _kind, text in rows(backend))


if FIRST:
    print("    the engine:", json.dumps(s.api("models/runtime/status")["runtime"])[:700], flush=True)
for backend in [] if FIRST else list(chats):
    s.say(chats[backend], f"Answer with the word I send, nothing else: WORD-{backend.upper()}1")
time.sleep(1)
for backend in [] if FIRST else list(chats):
    try:
        s.until(lambda: answers(backend, f"{backend.upper()}1-OK"), 120, f"{backend} answers through the Model Hub")
        print(f"ok  {backend} answers through the Model Hub", flush=True)
    except SystemExit:
        print(f"    {backend} does not answer here, left out:", rows(backend), flush=True)
        chats.pop(backend), late.pop(backend)
if "restarts" in sys.argv:  # A healthy engine: how long does a message take that comes right after a start?
    took = {backend: [] for backend in chats}
    both, site = "both" in sys.argv, next(Path(VENV).glob("lib/python*/site-packages"))
    new = {each.relative_to("row17/over-engines"): each.read_bytes() for each in Path("row17/over-engines").rglob("*.py")}
    old = {name: (site / name).read_bytes() for name in new}
    starts = 14 if both else 8
    for n in range(starts):
        if both:  # Turn by turn on one machine: even starts without the change, odd ones with it.
            for name, data in (new if n % 2 else old).items():
                (site / name).write_bytes(data)
        s.vibe("restart")
        s.until(lambda: s.api("version")["current"], 120, "the service answers again")
        sent, shown = {}, {backend: set() for backend in chats}
        for number, backend in enumerate(chats):
            for _ in range(40):  # It may not take a message in its very first moment.
                try:
                    s.say(chats[backend], f"Answer with the word I send, nothing else: WORD-{backend.upper()}{chr(65 + n)}9")
                    break
                except (OSError, RuntimeError):
                    time.sleep(0.1)
            sent[backend] = time.time()
        while time.time() - min(sent.values()) < 120 and len(sent) > sum(len(each) > n for each in took.values()):
            for backend in chats:
                if len(took[backend]) > n:
                    continue
                try:
                    shown[backend] |= {wait.get("reason") for wait in s.api(f"sessions/{chats[backend]}/turn-state").get("model_recovery") or []}
                except (OSError, RuntimeError, ValueError, KeyError):
                    pass
                if answers(backend, f"{backend.upper()}{chr(65 + n)}9-OK"):
                    took[backend].append(round(time.time() - sent[backend], 1))
            time.sleep(0.1)
        print(f"    start {n}: {[(backend, took[backend][-1] if len(took[backend]) > n else None, sorted(map(str, shown[backend]))) for backend in chats]}", flush=True)
        for backend in chats:
            must(len(took[backend]) > n, f"{backend}: answered after start {n}")
            if len(took[backend]) <= n:
                took[backend].append(120.0)
    for backend, each in took.items() if both else ():
        for name, half in (("without", each[2::2]), ("with", each[3::2])):  # The first two warm it up.
            print(f"RESULT {backend} {name}: middle {sorted(half)[len(half) // 2]} s, all {half}", flush=True)
    for backend, each in () if both else took.items():
        print(f"RESULT {backend}: middle {sorted(each)[len(each) // 2]} s, all {each}", flush=True)
    s.stop()
    print("RED: " + "; ".join(bad) if bad else "ALL GREEN", flush=True)
    sys.exit(bool(bad))
if not FIRST:
    (STATE / "mode").write_text("fails")
    subprocess.run(["pkill", "-9", "-f", f"{STATE}/real"])
time.sleep(2)
began = time.time()
for backend in chats:
    s.say(chats[backend], f"Answer with the word I send, nothing else: WORD-{backend.upper()}2")
told, last, pressed, sent_late, ended = {}, {}, False, False, None
if LEAVES:  # Its own way: the same provider, without our engine.
    own = WORK / "home" / ".claude"
    own.mkdir(parents=True, exist_ok=True)
    (own / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{PORT}", "ANTHROPIC_API_KEY": "inert-6972-own"}}))
left = None
while time.time() - began < MINUTES * 60:
    if not sent_late and time.time() - began > 30:
        sent_late = True
        for backend in late:
            s.say(late[backend], f"Answer with the word I send, nothing else: WORD-{backend.upper()}3")
    if LEAVES and left is None and time.time() - began > 60:
        must(not [1 for _at, _path, word in SEEN if word.startswith("CLAUDE")], "Claude Code has asked nobody yet")
        s.api("models/agents/claude/mode", {"mode": "direct"}, "PATCH")
        left = time.time()
        print("    he takes Claude Code off the Model Hub", flush=True)
    if left and "gone" not in told and answers("claude", "CLAUDE2-OK") and answers(late["claude"], "CLAUDE3-OK"):
        told["gone"] = round(time.time() - left)
    notice = next((r for r in page(chats.get("claude", "-")) if r["author"] != "user" and "did not start" in (r.get("text") or "")), None)
    if notice and not pressed:
        ended = (time.time() - began) / 60
        pressed = s.api(f"sessions/{chats['claude']}/messages", {"retry_for": notice["id"]}).get("id")
        print(f"    minute {ended:5.1f} he presses Retry under Claude Code's message: {pressed}", flush=True)
    for backend in chats:
        now = [row for row in rows(backend) if row[0] != "user"][0 if FIRST else 1:]
        state = s.api(f"sessions/{chats[backend]}/turn-state")
        line = (state.get("foreground"), [w.get("reason") for w in state.get("model_recovery") or []], now)
        if last.get(backend) != line:
            last[backend] = line
            told.setdefault(backend, []).append((round((time.time() - began) / 60, 1), line))
            print(f"    minute {(time.time() - began) / 60:5.1f} {backend}: {json.dumps(line, ensure_ascii=False)[:700]}", flush=True)
    time.sleep(5)
(STATE / "mode").write_text("runs")
if LEAVES:
    must(told.get("gone", 999) < 60, f"Claude Code's messages were answered without an engine, {told.get('gone')} s after he took it off the Hub")
if FIRST:
    must(not (STATE / "starts").exists(), "no engine was here all that time")
    (runtime / "downloads" / cached).write_bytes(packed)
there = time.time()
while time.time() - there < 180 and not all(answers(backend, f"{backend.upper()}2-OK") and answers(late[backend], f"{backend.upper()}3-OK") for backend in chats):
    time.sleep(1)
time.sleep(10)
for backend in chats:
    sent = sum(word == f"{backend.upper()}2-OK" for _at, _path, word in SEEN)
    must(answers(backend, f"{backend.upper()}2-OK") == 1, f"{backend}: answered once by itself after {MINUTES} minutes (at the provider {sent} times)")
    if answers(backend, f"{backend.upper()}2-OK") != 1:
        print("       its chat:", json.dumps(rows(backend), ensure_ascii=False)[:1500], flush=True)
for backend in late:
    sent = sum(word == f"{backend.upper()}3-OK" for _at, _path, word in SEEN)
    ordinary = sum(word == f"{backend.upper()}1-OK" for _at, _path, word in SEEN)  # A fresh chat too, with a healthy engine.
    must(answers(late[backend], f"{backend.upper()}3-OK") == 1, f"{backend}, sent once the engine was given up: answered once by itself (at the provider {sent} times)")
    if FIRST:
        for chat in (chats[backend], late[backend]):
            others = [row for row in rows(chat) if row[0] != "user" and "-OK" not in row[2]]
            must(not others, f"{backend}, a first message: nothing else was said in its chat: {others}")
        continue
    must(sent <= ordinary, f"{backend}: a fresh chat with a healthy engine asks the provider {ordinary} times, this one {sent}")
    others = [row for row in rows(late[backend]) if row[0] != "user" and "-OK" not in row[2]]
    must(not others, f"{backend}, sent once the engine was given up: nothing else was said in its chat: {others}")
if MINUTES > 9 and not inside and not FIRST and "claude" in chats:
    must(ended is not None and 7.5 < ended < 9, f"work inside Claude Code ended in our words before it asked anew: minute {ended}")
if bad:
    print(s.tail(120), flush=True)
if "trace" in sys.argv:
    for path in sorted((s.home / "logs").glob("vibe_remote.log*")):
        lines = path.read_text(errors="replace").splitlines()
        for n, each in enumerate(lines):
            if inside and any(word in each for word in ("ASKS ", "LIMIT ", "ENDS ", "claude_agent")):
                print("SEEN " + each[:420], flush=True)
            elif not inside and ("GIVES UP" in each or "DOWN " in each):
                print("TRACE " + "\nTRACE ".join(lines[n:n + 60]), flush=True)
s.stop()
print("RED: " + "; ".join(bad) if bad else "ALL GREEN", flush=True)
sys.exit(bool(bad))
