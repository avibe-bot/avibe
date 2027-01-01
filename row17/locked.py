"""Row h of 3.3.1rc8 on a signed App, nothing in it changed: the engine cannot start, two messages wait, a chat that needs no engine does not; then
it can again, and nobody presses anything. What kills the engine stands outside, for as long as KILL is set."""
import json
import os
import re
import secrets
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT, SEEN, KILL, KILLED = 18973, [], threading.Event(), []
GPT, CLAUDE = "gpt-6.3-astra", "claude-sonnet-4-6"
ENGINE = "cli-proxy-api"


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
        self.send("application/json", json.dumps({"object": "list", "data": [{"id": each, "object": "model", "type": "model", "display_name": each} for each in (GPT, CLAUDE)], "has_more": False}).encode())

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode(errors="replace")
        if "count_tokens" in self.path:
            return self.send("application/json", b'{"input_tokens": 9}')
        asked = re.findall(r"WORD-([A-Z]+[0-9])", body)
        word = f"{asked[-1]}-OK" if asked else "fine"
        SEEN.append((time.time(), self.path, word))
        stream = json.loads(body or "{}").get("stream")
        if self.path.split("?")[0].endswith("/messages"):
            message = {"id": "msg_1", "type": "message", "role": "assistant", "model": CLAUDE, "stop_reason": None, "stop_sequence": None, "content": [], "usage": {"input_tokens": 9, "output_tokens": 1}}
            if not stream:
                return self.send("application/json", json.dumps({**message, "stop_reason": "end_turn", "content": [{"type": "text", "text": word}]}).encode())
            events = [("message_start", {"message": message}), ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
                      ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": word}}), ("content_block_stop", {"index": 0}),
                      ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 3}}), ("message_stop", {})]
        else:
            part = {"type": "output_text", "text": word, "annotations": []}
            item = {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed", "content": [part]}
            reply = {"id": "resp_1", "object": "response", "created_at": 1, "status": "in_progress", "model": GPT, "output": [], "usage": None}
            done = {**reply, "status": "completed", "output": [item], "usage": {"input_tokens": 9, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 12}}
            if not stream:
                return self.send("application/json", json.dumps(done).encode())
            at = {"output_index": 0, "item_id": "msg_1", "content_index": 0}
            events = [("response.created", {"response": reply}), ("response.output_item.added", {"output_index": 0, "item": {**item, "status": "in_progress", "content": []}}),
                      ("response.content_part.added", {**at, "part": {**part, "text": ""}}), ("response.output_text.delta", {**at, "delta": word}), ("response.output_text.done", {**at, "text": word}),
                      ("response.content_part.done", {**at, "part": part}), ("response.output_item.done", {"output_index": 0, "item": item}), ("response.completed", {"response": done})]
        self.send("text/event-stream", "".join(f"event: {kind}\ndata: {json.dumps({'type': kind, 'sequence_number': n, **data})}\n\n" for n, (kind, data) in enumerate(events)).encode())


def killer():
    while True:
        KILL.wait()
        if os.name == "nt":
            done = subprocess.run(["taskkill", "/F", "/IM", f"{ENGINE}.exe"], capture_output=True, text=True)
        else:
            done = subprocess.run(["/usr/bin/pkill", "-9", "-x", ENGINE], capture_output=True, text=True)
        if done.returncode == 0:
            KILLED.append(time.time())
        time.sleep(0.05)


def quiet(ask, other=None):
    try:
        return ask()
    except (OSError, RuntimeError, ValueError, KeyError, StopIteration):
        return other


def until(test, seconds, what):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := quiet(test):
            return value
        time.sleep(1)
    raise SystemExit(f"not within {seconds} s: {what}")


def say(service, chat, word):
    service.call(f"sessions/{chat}/messages", {"text": f"Answer with the word I send, nothing else: WORD-{word}", "metadata": {"client_message_id": secrets.token_hex(8)}})


def said(service, chat):
    return [(r["author"], r.get("type"), (r.get("text") or "")[:300]) for r in quiet(lambda: service.rows(chat), [])]


def answers(service, chat, word):
    return sum(author != "user" and f"{word}-OK" in text for author, _kind, text in said(service, chat))


def waits(service, chat):
    return [(w.get("reason"), w.get("next_eligible_at")) for w in quiet(lambda: service.call(f"sessions/{chat}/turn-state").get("model_recovery"), None) or []]


def health(service):
    return quiet(lambda: service.call("models/runtime/status")["runtime"]["status"].get("health"))


def own_way(home, config, roots):
    """Claude Code on its own way: installed as a person does, and the provider named in his own settings. The App is not running."""
    program = next((each for root in (Path(__file__).resolve().parent, *roots) for each in Path(root).rglob("claude.exe" if os.name == "nt" else "claude") if each.parent.name == "_bundled" and each.is_file()), None)
    if program is None:
        return None
    (Path(home) / ".claude").mkdir(parents=True, exist_ok=True)
    (Path(home) / ".claude/settings.json").write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{PORT}", "ANTHROPIC_API_KEY": "inert-6972-own"}}), encoding="utf-8")
    saved = json.loads(Path(config).read_text(encoding="utf-8"))
    saved["agents"]["claude"].update(enabled=True, cli_path=str(program))
    Path(config).write_text(json.dumps(saved), encoding="utf-8")
    return program


def provider(service):
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", PORT), Provider).serve_forever, daemon=True).start()
    threading.Thread(target=killer, daemon=True).start()
    until(lambda: "vibey" in {each["backend"] for each in service.call("agents")["agents"]}, 120, "Vibey is there")
    source = until(lambda: service.call("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name="Ours", base_url=f"http://127.0.0.1:{PORT}/v1", key="inert-6972-fixture"))["source"], 240, "the provider is taken")
    have = service.call("models/agents/vibey/models")["agent"].get("catalog_models") or []
    if GPT not in {each.get("id") for each in have}:
        service.call("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": GPT, "origin": "manual"}]}, "PUT")
    service.call(f"models/agents/vibey/chain?model={GPT}", {"hops": [{"source_id": source["id"], "model_id": GPT}]}, "PUT")


def chats(service, work):
    """Two chats through the Model Hub and one that needs no engine. Each has answered once with a healthy engine."""
    folder = Path(work) / "project"
    folder.mkdir(exist_ok=True)
    made = service.call("projects", {"folder_path": str(folder), "display_name": "Row h"})
    project = made.get("project", made)["id"]
    names = {each["backend"]: each["name"] for each in until(lambda: service.call("agents")["agents"], 60, "the Agents")}
    found = {name: service.call("sessions", {"project_id": project, "agent_name": "vibey", "model": GPT, "title": name})["id"] for name in ("FIRST", "SECOND")}
    if "claude" in names:
        quiet(lambda: service.call("models/agents/claude/mode", {"mode": "direct"}, "PATCH"))
        found["OWN"] = service.call("sessions", {"project_id": project, "agent_name": names["claude"], "model": CLAUDE, "title": "OWN"})["id"]
    for name, chat in list(found.items()):
        say(service, chat, f"{name}1")
        try:
            until(lambda: answers(service, chat, f"{name}1"), 150, f"{name} answers")
            print(f"ok  {name}: answered with a healthy engine", flush=True)
        except SystemExit:
            print(f"BAD {name}: no answer with a healthy engine: {said(service, chat)}", flush=True)
            found.pop(name)
    return found


def locked(service, chats, must, look=None):
    """The App has just been started again, and every engine is killed."""
    must({"FIRST", "SECOND", "OWN"} <= set(chats), f"all three chats had answered before: {sorted(chats)}")
    must(health(service) != "ok", f"the engine does not run after the start: {health(service)}")
    began = time.time()
    at = lambda: round(time.time() - began, 1)  # noqa: E731
    for name in chats:
        say(service, chats[name], f"{name}2")
    last, told, own, due, off, healed, waited = {}, {}, None, None, None, {}, 0
    while at() < 2400:
        for name, chat in chats.items():
            now = (waits(service, chat), [row for row in said(service, chat) if row[0] != "user" and "1-OK" not in row[2]])
            if last.get(name) != now:
                last[name] = now
                print(f"  {at():7} s  {name}: {json.dumps(now, ensure_ascii=False)[:600]}", flush=True)
            if name != "OWN" and any(reason == "engine_does_not_start" and when for reason, when in now[0]):
                told.setdefault(name, at())
                due = max(when for reason, when in now[0] if when)
            if answers(service, chat, f"{name}2"):
                if name == "OWN" and own is None:
                    own = at()
                elif name != "OWN":
                    healed.setdefault(name, at())
        if off is None and (len(told) == 2 and at() > max(told.values()) + 25 or at() > 240):
            if look:
                print("  THE PAGE SAYS:", repr((look("waits", chats["FIRST"]) or "")[-700:]), flush=True)
            must(not healed, "no message through the Model Hub was answered while no engine could start")
            KILL.clear()
            off = at()
            print(f"  {off:7} s  nothing kills the engine any more ({len(KILLED)} were killed); the page says it is tried again at {due}", flush=True)
        if off is not None and len(healed) == 2:
            break
        if any(waits(service, chats[name]) for name in ("FIRST", "SECOND") if name in chats):
            waited = at()
        if off is not None and at() > max(off, waited) + 120 and not healed:
            break  # Nobody has waited for two minutes, and nobody was answered. Between the two lie some seconds.
        time.sleep(1)
    time.sleep(15)
    must(own is not None and own < 60, f"the chat that needs no engine was answered after {own} s, before the engine came back")
    must(len(told) == 2, f"both waiting chats say that the engine does not start, and until when: after {told} s")
    late = None if due is None or off is None else round(datetime.fromisoformat(due).timestamp() - began, 1)
    must(len(healed) == 2, f"it healed by itself, nobody pressed anything: answered after {healed} s; announced for {late} s, possible since {off} s")
    for name, chat in chats.items():
        rows = [row for row in said(service, chat) if row[0] != "user"]
        sent, ordinary = (sum(word == f"{name}{n}-OK" for _at, _path, word in SEEN) for n in (2, 1))
        must(answers(service, chat, f"{name}2") == 1 and sent <= ordinary, f"{name}: answered {answers(service, chat, f'{name}2')} time(s), at the provider {sent} (with a healthy engine {ordinary})")
        others = [row for row in rows if "-OK" not in row[2]]
        must(not others, f"{name}: nothing else was said: {others}")
    must(health(service) == "ok", f"the engine runs: {health(service)}")
    if look:
        print("  THE PAGE SAYS:", repr((look("healed", chats["FIRST"]) or "")[-400:]), flush=True)
    print("    now:", datetime.now(timezone.utc).isoformat(timespec="seconds"), flush=True)
