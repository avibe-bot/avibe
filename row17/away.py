"""_tmp/scenes/provider-away-goes-on.md on an installed package: a real outage of seven minutes, real programs, real clock.
away.py WORK VENV down|503|429 [restart]. down: nobody listens at the provider's address; 503 and 429: it says so."""
import collections
import gzip
import io
import json
import re
import sys
import threading
import time
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
WORK, VENV, HOW, RESTART = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3], "restart" in sys.argv
sys.argv[3] = "1"
exec(Path("row17/long_wait.py").read_text().split("\nserver = ")[0].replace('"input_tokens": 9', '"input_tokens": 9000'))
OUTAGE, EFFECTS = 420, WORK / "effects.log"
gate, arrived, away, began, hits, refused, no_tool = threading.Condition(), set(), False, None, [], [], set()
strict = False  # From then on the second key is refused.


def call(name, tools):
    """The program's own tool for a command, and its words for one."""
    found = [each.get("function", each) for each in tools if re.fullmatch(r"(?i)bash|exec_command|shell_command|shell|local_shell", str(each.get("function", each).get("name")))]
    if not found:
        no_tool.add((name, tuple(str(each.get("name") or each.get("type")) for each in tools)[:40]))
        return None, None
    tool = found[0]
    kinds = (tool.get("input_schema") or tool.get("parameters") or {}).get("properties") or {}
    line, words = f"echo {name} >> {EFFECTS}", {}
    for key in ("command", "cmd"):
        if key in kinds:
            words[key] = ["bash", "-lc", line] if kinds[key].get("type") == "array" else line
    if "description" in kinds:
        words["description"] = "Write one line"
    return tool["name"], words


class Away(Provider):  # noqa: F821
    def refuse(self, side):
        refused.append((time.time() - began, side))
        if HOW == "down":
            self.close_connection = True
            return self.connection.close()
        code, kind = (503, "server_error") if HOW == "503" else (429, "rate_limit_error" if side == "claude" else "rate_limit_exceeded")
        error = {"type": "error", "error": {"type": "overloaded_error" if code == 503 else kind, "message": "Come back later."}} if side == "claude" else {"error": {"type": kind, "code": kind, "message": "Come back later."}}
        self.say(code, "application/json", json.dumps(error).encode())

    def say(self, code, kind, data):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
            self.headers.replace_header("Content-Length", str(len(raw)))
        text, side = raw.decode(errors="replace"), "claude" if "/messages" in self.path else "gpt"
        if strict and "wrong" in (self.headers.get("Authorization") or ""):
            hits.append((time.time(), "WRONG", "401"))
            return self.say(401, "application/json", b'{"error": {"type": "invalid_request_error", "code": "invalid_api_key", "message": "Incorrect API key provided."}}')
        marks = re.findall(r"(WORD|STEP)-([A-Z]+[0-9])", text)
        kind, name = marks[-1] if marks else ("WORD", "-")
        token = f"call_{name}"
        done = kind == "STEP" and text.count(token) >= 2
        if done and began is None:
            with gate:
                arrived.add(name)
                gate.notify_all()
                gate.wait_for(lambda: began is not None, 200)
        if away:
            return self.refuse(side)
        hits.append((time.time(), name, "answer" if kind == "WORD" or done else "step"))
        body = json.loads(text or "{}")
        tool, words = call(name, body.get("tools") or []) if kind == "STEP" and not done and "count_tokens" not in self.path else (None, None)
        if tool is None:
            self.headers.replace_header("Content-Length", str(len(raw)))
            # The provider of long_wait.py looks for WORD-.
            raw = re.sub(rb"STEP-([A-Z]+[0-9])", rb"WORD-\1", raw)
            self.headers.replace_header("Content-Length", str(len(raw)))
            line, self.rfile = self.rfile, io.BytesIO(raw)
            try:
                return super().do_POST()
            finally:
                self.rfile = line
        if side == "claude":
            message = {"id": "msg_1", "type": "message", "role": "assistant", "model": MODELS["claude"], "stop_reason": None, "stop_sequence": None, "content": [], "usage": {"input_tokens": 9000, "output_tokens": 1}}  # noqa: F821
            events = [("message_start", {"message": message}), ("content_block_start", {"index": 0, "content_block": {"type": "tool_use", "id": token, "name": tool, "input": {}}}),
                      ("content_block_delta", {"index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps(words)}}), ("content_block_stop", {"index": 0}),
                      ("message_delta", {"delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 3}}), ("message_stop", {})]
        else:
            item = {"id": f"fc_{name}", "type": "function_call", "status": "completed", "call_id": token, "name": tool, "arguments": json.dumps(words)}
            reply = {"id": "resp_1", "object": "response", "created_at": 1, "status": "in_progress", "model": MODELS["codex"], "output": [], "usage": None}  # noqa: F821
            finished = {**reply, "status": "completed", "output": [item], "usage": {"input_tokens": 9000, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 9003}}
            at = {"output_index": 0, "item_id": item["id"]}
            events = [("response.created", {"response": reply}), ("response.output_item.added", {"output_index": 0, "item": {**item, "status": "in_progress", "arguments": ""}}),
                      ("response.function_call_arguments.delta", {**at, "delta": item["arguments"]}), ("response.function_call_arguments.done", {**at, "arguments": item["arguments"]}),
                      ("response.output_item.done", {"output_index": 0, "item": item}), ("response.completed", {"response": finished})]
        self.say(200, "text/event-stream", "".join(f"event: {kind}\ndata: {json.dumps({'type': kind, 'sequence_number': n, **data})}\n\n" for n, (kind, data) in enumerate(events)).encode())


class Server(ThreadingHTTPServer):  # noqa: F821
    allow_reuse_address, daemon_threads, block_on_close = True, True, False


def listen():
    server = Server(("127.0.0.1", PORT), Away)  # noqa: F821
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


server = listen()
s = kit.Service(VENV, WORK)  # noqa: F821
for folder in (WORK / "home", s.home, kit.PROBE):  # noqa: F821
    folder.mkdir(parents=True, exist_ok=True)
s.python(kit.SEED.replace("c.save(", "c.agents.claude.enabled = c.agents.codex.enabled = c.agents.opencode.enabled = True\nc.save(", 1))  # noqa: F821
s.vibe("start")
print("==", s.until(lambda: s.api("version")["current"], 120, "the service answers"), HOW, "restart" if RESTART else "", flush=True)
s.until(lambda: {"vibey", "claude", "codex", "opencode"} <= {each["backend"] for each in s.api("agents")["agents"]}, 90, "the four programs are there")
sources = {}
for label, protocol, url in (("Claude-Relay", "anthropic", ""), ("GPT-Relay", "openai_responses", "/v1"), ("Wrong-Key", "openai_responses", "/v1")):
    sources[label] = s.until(lambda: s.api("models/sources", dict(kind="api_key", vendor="custom", protocol=protocol, display_name=label, base_url=f"http://127.0.0.1:{PORT}{url}", key=f"inert-{'wrong' if label == 'Wrong-Key' else protocol}"))["source"]["id"], 240, f"{label} is taken")  # noqa: F821
agents, chats = {each["backend"]: each["name"] for each in s.api("agents")["agents"]}, {}


def chat(name, backend, model, source):
    if backend != "vibey":
        s.api(f"models/agents/{backend}/mode", {"mode": "hub"}, "PATCH")
    have = s.api(f"models/agents/{backend}/models")["agent"].get("catalog_models") or []
    if model not in {each.get("id") for each in have}:
        s.api(f"models/agents/{backend}/models", {"baseline": have, "models": [*have, {"id": model, "origin": "manual", **({"native_protocol": "openai_responses"} if backend == "opencode" else {})}]}, "PUT")
    s.until(lambda: s.api(f"models/agents/{backend}/chain?model={model}", {"hops": [{"source_id": sources[source], "model_id": model}]}, "PUT"), 30, f"{name} has its route")
    chats[name] = s.api("sessions", {"project_id": None, "agent_name": agents[backend], "model": model, "title": name})["id"]


PROGRAMS = {"CLAUDE": ("claude", MODELS["claude"], "Claude-Relay"), "CODEX": ("codex", MODELS["codex"], "GPT-Relay"), "OPENCODE": ("opencode", MODELS["opencode"], "GPT-Relay"), "VIBEY": ("vibey", MODELS["vibey"], "GPT-Relay")}  # noqa: F821
for name, rest in PROGRAMS.items():
    chat(name, *rest)
for name in ("STOPPED", "PRESSED", "TASKS"):
    chat(name, "vibey", MODELS["vibey"], "GPT-Relay")  # noqa: F821
chat("WRONG", "vibey", "gpt-6.2-sol", "Wrong-Key")


def page(name):
    try:
        return s.page(chats[name])
    except (OSError, RuntimeError, ValueError, KeyError):
        return []


def rows(name):
    return [(r["author"], r.get("type"), (r.get("text") or "")[:300]) for r in page(name)]


def answers(name, number):
    return sum(author != "user" and f"{name}{number}-OK" in text for author, _kind, text in rows(name))


def waiting(name):
    return [r for r in page(name) if (r.get("content") or {}).get("quota_continuation")]


def show(name):
    print(f"       {name}:", json.dumps(rows(name), ensure_ascii=False)[:1500], flush=True)


def check(ok, what, *names):
    must(ok, what)  # noqa: F821
    if not ok:
        for name in names:
            show(name)


for name in chats:
    s.say(chats[name], f"Answer with the word I send, nothing else: WORD-{name}1")
    time.sleep(3)
for name in chats:
    s.until(lambda: answers(name, 1), 150, f"{name} answers")
EFFECTS.write_text("")
for name in PROGRAMS:
    s.say(chats[name], f"Run the one command you need, once, then say you are done: STEP-{name}2")
with gate:
    gate.wait_for(lambda: len(arrived) == 4, 150)
    print("    their step is done, and the provider is asked again:", sorted(arrived), "no tool:", no_tool, flush=True)
    must(len(arrived) == 4, "all four had done their step when the provider went away")  # noqa: F821
    away, strict, began = True, True, time.time()
    gate.notify_all()
if HOW == "down":
    server.shutdown()
    server.server_close()
lines = EFFECTS.read_text().split()
check(sorted(lines) == sorted(f"{name}2" for name in PROGRAMS), f"each step was done once before: {lines}")
for name in ("STOPPED", "PRESSED"):
    s.say(chats[name], f"Answer with the word I send, nothing else: WORD-{name}2")
if HOW != "down":
    asked = time.time()
    s.say(chats["WRONG"], "Answer with the word I send, nothing else: WORD-WRONG2")
s.vibe("task", "add", "--name", "every minute", "--session-id", chats["TASKS"], "--cron", "* * * * *", "--message", "Answer with the word I send, nothing else: WORD-TASKS2")
if HOW != "down":
    s.until(lambda: any(a != "user" and t != "result" and "1-OK" not in x for a, t, x in rows("WRONG")), 60, "the wrong key is said")
    print(f"    the wrong key is said after {time.time() - asked:.0f} s:", rows("WRONG")[-1], flush=True)
    check(not waiting("WRONG") and time.time() - asked < 60, "a wrong key waits for nobody", "WRONG")
told = {}
six = (*PROGRAMS, "STOPPED", "PRESSED")
while time.time() - began < 215 and not all(name in told for name in six):
    for name in chats:
        if name not in told and waiting(name):
            told[name] = round(time.time() - began)
    time.sleep(3)
print("    the sentence came after, seconds:", told, flush=True)
for name in (*PROGRAMS, "STOPPED", "PRESSED"):
    source = "Claude-Relay" if name == "CLAUDE" else "GPT-Relay"
    seen = waiting(name)
    check(told.get(name, 999) <= 150, f"{name} says it after two minutes: {told.get(name)}", name)
    check([r["text"] for r in seen] == [f"Can't reach {source}. This goes on by itself when it's back."] and not any("has ended" in x for _a, _t, x in rows(name)), f"{name} says that it waits, once", name)
if waiting("STOPPED"):
    s.api(f"sessions/{chats['STOPPED']}/quota-continuations/{waiting('STOPPED')[0]['content']['quota_continuation']['id']}/cancel", {})
line = (waiting("PRESSED") or [{}])[0].get("id")
for press in (1, 2) if line else ():
    # Twice on the same line: the second time once the first try has failed.
    before, at = sum(side == "gpt" for _at, side in refused), time.time()
    for _ in range(80):
        try:
            pressed = s.api(f"sessions/{chats['PRESSED']}/messages", {"retry_for": line})
            break
        except (OSError, RuntimeError, ValueError) as error:  # While it is being tried, a press is refused.
            pressed = {"refused": str(error)[:200]}
            time.sleep(2)
    print(f"    press {press}, {time.time() - began:.0f} s after it went away (waited {time.time() - at:.0f} s to be taken):", {k: pressed.get(k) for k in ("id", "state", "queued", "delivery_state", "refused") if k in pressed}, flush=True)
    check("refused" not in pressed, f"press {press} is taken", "PRESSED")
    if HOW != "down":
        at = time.time()
        while time.time() - at < 30 and sum(side == "gpt" for _at, side in refused) == before:
            time.sleep(0.5)
        check(sum(side == "gpt" for _at, side in refused) > before, f"press {press} asks the provider at once: after {time.time() - at:.0f} s", "PRESSED")
    time.sleep(10)
if RESTART:
    s.vibe("restart")
    s.until(lambda: s.api("version")["current"], 120, "the service answers again")
    print(f"    restarted, {time.time() - began:.0f} s after it went away", flush=True)
time.sleep(max(0, OUTAGE - (time.time() - began)))
away = False
if HOW == "down":
    server = listen()
back = time.time()
print(f"    the provider is back after {back - began:.0f} s; it refused {len(refused)} requests at {[round(at) for at, _ in refused][:50]}", flush=True)
done = {}
while time.time() - back < 420 and len(done) < 5:
    for name in (*PROGRAMS, "PRESSED"):
        if name not in done and answers(name, 2):
            done[name] = round(time.time() - back)
    time.sleep(2)
print("RESULT answered by themselves, seconds after it was back:", done, flush=True)
relay = [done.get(name, 999) for name in ("CODEX", "OPENCODE", "VIBEY", "PRESSED")]
check(max(relay) - min(relay) <= 75, f"who waits for the same relay goes on soon after the first of them, whatever the program: {max(relay) - min(relay)} s apart")
time.sleep(75)
for name in (*PROGRAMS, "PRESSED"):
    check(answers(name, 2) == 1, f"{name} went on by itself and answered once", name)
    others = [x for a, t, x in rows(name) if t == "notify"]
    check(len(others) == 1 and others[0].startswith("Can't reach "), f"{name} was told once: {others}", name)
lines = collections.Counter(EFFECTS.read_text().split())
check(lines == {f"{name}2": 1 for name in PROGRAMS}, f"no step was done twice: {dict(lines)}", *PROGRAMS)
check(not answers("STOPPED", 2), "the one he ended stayed ended", "STOPPED")
runs = [round(at - back) for at, name, _ in hits if name == "TASKS2" and at > back]
print("RESULT the task due every minute reached the provider, seconds after it was back:", runs, flush=True)
first = [at for at in runs if at <= (min(runs or [0]) + 45)]
check(0 < len(first) <= 4 and len(waiting("TASKS")) == 0, f"the task comes back without a burst: {len(first)} requests in its first 45 s", "TASKS")  # One for the work cut, one for a run, each with its closing question.
check(sum(t == "notify" for _a, t, _x in rows("TASKS")) <= 1, "its chat was told once", "TASKS")
if bad:  # noqa: F821
    print(s.tail(120), flush=True)
s.stop()
print("RED: " + "; ".join(bad) if bad else "ALL GREEN", flush=True)  # noqa: F821
sys.exit(bool(bad))  # noqa: F821
