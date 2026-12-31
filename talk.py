"""Quotes and emojis with a partner, over update and way back: old, new, old, new. The real path (service, engine, Turn,
`vibe send`); only the model is a stand-in, which writes down every word it is told.

    python talk.py OLD_VENV NEW_VENV WORKDIR

Everything is made up and stays in WORKDIR. Exit 0 only when every line says ok.
"""
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

OLD, NEW, WORK = sys.argv[1], sys.argv[2], Path(sys.argv[3]).resolve()
HOME, BASE, PORT, MODEL, KEY = WORK / "avibe", "http://127.0.0.1:5123", 29512, "stand-in", secrets.token_hex(16)
bad = []


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


# -- the stand-in model -------------------------------------------------------------------------------------------------
class Model:
    asked: list[list[str]] = []  # Every request of the partner: all texts it was given so far, in order.
    go = threading.Event()


def texts(message):
    content = message["content"]
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    return [block["text"] for block in blocks if block["type"] == "text"]


def answer(messages):
    """What the partner does: a command in its shell, or nothing more."""
    last = messages[-1]
    said = "\n".join(texts(last)) if last["role"] == "user" else ""
    if "HOLD" in said:
        Model.go.wait(150)
    found = re.findall(r"\[Topic (\S+?)/(\d+)", said)
    if found and "PLEASE ANSWER" in said:
        return f"vibe send {found[-1][0]}/{found[-1][1]} <<'M'\nHeard {found[-1][1]}.\nM"
    if found and "PLEASE REACT" in said:
        return f"vibe send --react 👍 {found[-1][0]}/{found[-1][1]}"
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def allowed(self):
        """The service asks once without a key, to see that the key matters."""
        ok = KEY in (self.headers.get("x-api-key"), (self.headers.get("Authorization") or "").removeprefix("Bearer "))
        if not ok:
            self.send(403, b"{}", "application/json")
        return ok

    def do_GET(self):
        if self.allowed():
            self.send(200, json.dumps({"data": [{"id": MODEL, "display_name": MODEL, "type": "model", "created_at": "2026-12-20T00:00:00Z"}],
                                       "has_more": False}).encode(), "application/json")

    def send(self, status, body, kind):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self.allowed():
            return None
        if "count_tokens" in self.path:
            return self.send(200, b'{"input_tokens": 128}', "application/json")
        if not self.path.startswith("/v1/messages"):
            return self.send(404, b"{}", "application/json")
        if not body.get("model") or not body.get("messages"):  # The service asks whether this speaks the protocol at all.
            return self.send(400, json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "model: Field required"}}).encode(),
                             "application/json")
        command, final = None, "Done."
        if any(tool.get("name") == "bash" for tool in body.get("tools") or ()):
            Model.asked.append([text for message in body["messages"] if message["role"] == "user" for text in texts(message)])
            command = answer(body["messages"])
            if isinstance(command, dict):  # Words for its final message instead of a command.
                command, final = None, command["final"]
        block = ({"type": "tool_use", "id": "toolu_" + secrets.token_hex(8), "name": "bash", "input": {}} if command
                 else {"type": "text", "text": ""})
        delta = ({"type": "input_json_delta", "partial_json": json.dumps({"command": command})} if command
                 else {"type": "text_delta", "text": final})
        head = {"id": "msg_" + secrets.token_hex(8), "type": "message", "role": "assistant", "model": body["model"], "content": [],
                "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 9, "output_tokens": 1}}
        events = [{"type": "message_start", "message": head}, {"type": "content_block_start", "index": 0, "content_block": block},
                  {"type": "content_block_delta", "index": 0, "delta": delta}, {"type": "content_block_stop", "index": 0},
                  {"type": "message_delta", "delta": {"stop_reason": "tool_use" if command else "end_turn", "stop_sequence": None},
                   "usage": {"output_tokens": 8}}, {"type": "message_stop"}]
        try:
            self.send(200, "".join(f"event: {each['type']}\ndata: {json.dumps(each)}\n\n" for each in events).encode(), "text/event-stream")
        except OSError:
            pass  # The service went away meanwhile.


def told(words):
    """How often the partner has been told a line with these words, in all it remembers."""
    return sum(line.count(words) for text in (Model.asked[-1] if Model.asked else []) for line in text.splitlines())


# -- the service -------------------------------------------------------------------------------------------------------
class Web:
    def __init__(self):
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(CookieJar()))

    def __call__(self, path, data=None, method=None, status=None):
        method = method or ("GET" if data is None else "POST")
        headers = {"Origin": BASE, "Accept": "application/json", "Content-Type": "application/json"}
        if method != "GET":
            headers["X-Vibe-CSRF-Token"] = self("csrf-token")["csrf_token"]
        request = urllib.request.Request(f"{BASE}/api/{path}", None if data is None else json.dumps(data).encode(), headers, method=method)
        try:
            with self.opener.open(request, timeout=40) as reply:
                return json.load(reply)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{method} {path}: {error.code} {error.read()[:400]!r}") from None


api = Web()


def env(venv):
    return {**{k: os.environ[k] for k in ("LANG", "TERM") if k in os.environ}, "PATH": f"{venv}/bin:/usr/local/bin:/usr/bin:/bin",
            "HOME": str(WORK / "home"), "AVIBE_HOME": str(HOME), "VIBE_SHOW_RUNTIME_OFFLINE": "1", "VIBE_ASKILL_AUTO_UPDATE": "0",
            "VIBE_INSTALL_SKIP_ASKILL": "1"}


def vibe(venv, *words):
    done = subprocess.run([f"{venv}/bin/vibe", *words], env=env(venv), cwd=WORK, capture_output=True, text=True, timeout=300)
    if done.returncode:
        raise SystemExit(f"vibe {' '.join(words)}: {done.returncode}\n{done.stdout[-1500:]}\n{done.stderr[-1500:]}")


def until(test, seconds, what):
    end, last = time.monotonic() + seconds, None
    while time.monotonic() < end:
        try:
            if value := test():
                return value
        except (OSError, RuntimeError, ValueError) as error:
            last = error
        time.sleep(0.25)
    raise SystemExit(f"not within {seconds} s: {what} ({last})\n" + "\n".join(tail()))


def tail():
    return [line for path in sorted((HOME / "logs").glob("vibe_*.log")) for line in path.read_text(errors="replace").splitlines()[-25:]]


def idle():
    state = api("sessions/ses_main/turn-state")
    return state["foreground"] == "idle" and not state["in_flight"] and not state["pending_input_count"]


def settled(seconds=90):
    until(idle, seconds, "the partner is idle")
    time.sleep(1.5)
    until(idle, seconds, "the partner is idle")


def up(venv, label):
    vibe(venv, "start")
    version = until(lambda: api("version")["current"], 120, f"{label} answers")
    until(lambda: "vibey" in {each["backend"] for each in api("agents")["agents"]}, 60, "the backend is there")
    print(f"== {label}: runs {version}", flush=True)


def rows(sql, *args):
    with sqlite3.connect(f"file:{HOME}/state/vibe.sqlite?mode=ro", uri=True, timeout=10) as conn:
        return conn.execute(sql, args).fetchall()


def page(chat):
    return api(f"sessions/{chat}/messages?limit=80")["messages"]


def say(chat, words, quote=None):
    api(f"sessions/{chat}/messages", {"text": words, **({"quote": quote} if quote else {}),
                                      "metadata": {"client_message_id": secrets.token_hex(8)}})
    return until(lambda: next((row for row in page(chat) if row["author"] == "user" and words in (row["text"] or "")), None)
                 if "HOLD" not in words else {"id": "held"}, 60, f"{words!r} stands in the chat")


def heard(chat, message):
    """The partner's answer to a message of his."""
    return until(lambda: next((row for row in page(chat) if row["author"] == "agent" and row["text"] == f"Heard {message['number']}."), None),
                 90, f"the answer to {message['number']}")


def react(chat, message, emoji):
    return api(f"sessions/{chat}/messages/{message['id']}/reaction", {"emoji": emoji}, "PUT")


def worn(chat, message):
    return " ".join(each["emoji"] for each in next(row for row in page(chat) if row["id"] == message["id"]).get("reactions") or [])


def model_source():
    """The stand-in as the only source of Vibey."""
    api("models/sources", {"kind": "api_key", "vendor": "anthropic", "protocol": "anthropic", "display_name": "Stand-in",
                           "base_url": f"http://127.0.0.1:{PORT}", "key": KEY})
    (source,) = api("models/sources")["sources"]
    prefix = "models/agents/vibey/"
    if api(prefix + "sources")["agent"]["sources"]["order"] != [source["id"]]:
        api(prefix + "sources", {"order": [source["id"]]}, "PUT")
    old = api(prefix + "models")["agent"]["catalog_models"]
    if not any(each["id"] == MODEL for each in old):
        fields = ("id display_name origin models_dev_id context_window max_output_tokens input_modalities output_modalities "
                  "supports_tools supports_reasoning reasoning_efforts").split()
        (choice,) = [each for each in api(prefix + "models/candidates")["candidates"]["providers"] if each["id"] == MODEL]
        (supplier,) = choice["suppliers"]
        base = [{k: each[k] for k in fields if k in each} for each in old]
        api(prefix + "models", {"baseline": base, "models": base + [{k: choice[k] for k in fields if k in choice}],
                                "expected_suppliers": {MODEL: [{k: supplier[k] for k in ("source_id", "model_id")}]}}, "PUT")


SEED = ("from config import paths; from core.services import settings; paths.ensure_data_dirs(); c = settings.default_config(); "
        "c.ui.setup_host = '127.0.0.1'; c.ui.setup_port = 5123; c.ui.open_browser = False; c.setup_completed = True; c.language = 'en'; "
        "c.update.check_interval_minutes = 0; c.update.auto_update = False; c.platforms.enabled = []; c.platforms.primary = 'avibe'; "
        "c.save(paths.get_config_path())")


def main():
    for folder in (WORK / "home", HOME):
        folder.mkdir(parents=True)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    subprocess.run([f"{OLD}/bin/python", "-c", SEED], env=env(OLD), cwd=WORK, check=True, timeout=60)

    up(OLD, "old-1")
    until(lambda: model_source() or True, 240, "the stand-in is a source")
    api("sessions/main")
    api("sessions/ses_main", {"model": MODEL}, "PATCH")
    api("settings/experimental/topic-list", {"enabled": True}, "PUT")
    chat = api("sessions", {"partner": "main", "project_id": None})["id"]
    first = say(chat, "First tea. PLEASE ANSWER")
    first_answer = heard(chat, first)
    second = say(chat, "Second tea. PLEASE ANSWER")
    second_answer = heard(chat, second)
    settled()
    must(True, f"the partner answers on the old version, by its own command ({first_answer['number']}, {second_answer['number']})")
    vibe(OLD, "stop")

    up(NEW, "new-1")
    quoted = say(chat, "Third tea. PLEASE ANSWER", {"message_id": first_answer["id"], "text": f"Heard {first['number']}"})
    heard(chat, quoted)
    settled()
    must(told(f"> Heard {first['number']}") == 1, "a quote sent on the new version is read by the partner")
    before = (len(page(chat)), json.dumps(api(f"sessions/{chat}/queue")), api(f"sessions/{chat}/bootstrap")["unread_count"])
    line = f"on your message {first_answer['number']}"
    react(chat, first_answer, "🔥")
    time.sleep(2)
    react(chat, first_answer, "❤️")
    time.sleep(9)
    settled()
    must((told(f"put 🔥 {line}"), told(f"put ❤️ {line}")) == (0, 1), "changed within five seconds: told once, the last one")
    react(chat, second_answer, "🔥")
    time.sleep(2)
    react(chat, second_answer, None)
    time.sleep(9)
    settled()
    must(told(f"on your message {second_answer['number']}") + told(f"from your message {second_answer['number']}") == 0,
         "put and taken back within five seconds: never told")
    react(chat, second_answer, "🎉")
    time.sleep(1)
    vibe(NEW, "stop")
    must(told(f"put 🎉 on your message {second_answer['number']}") == 0, "restart: stopped within the five seconds, not told yet")
    up(NEW, "new-1 again")
    time.sleep(8)
    settled()
    must(told(f"put 🎉 on your message {second_answer['number']}") == 1, "restart: told once afterwards")
    after = (len(page(chat)), json.dumps(api(f"sessions/{chat}/queue")), api(f"sessions/{chat}/bootstrap")["unread_count"])
    must(before == after, f"no row, nothing waiting, nothing unread came of it: {before} {after}")
    must("The user put" not in json.dumps([page(chat), page("ses_main"), api("inbox")]), "its line stands in no chat and not in the Inbox")
    mine = say(chat, "Fourth tea. PLEASE REACT")
    until(lambda: worn(chat, mine) == "👍", 60, "the partner's own emoji")
    settled()

    Model.go.clear()
    say(chat, "Fifth tea. HOLD")
    until(lambda: any("Fifth tea" in text for text in Model.asked[-1]), 60, "the partner is busy")
    third_answer = next(row for row in page(chat) if row["text"] == f"Heard {quoted['number']}.")
    react(chat, third_answer, "👏")
    # A partner at work takes it into its running Turn at once, or it waits in the queue. The model has read it in neither case.
    where = until(lambda: rows("SELECT 'waits in the queue' FROM message_deliveries WHERE state!='accepted' AND dispatch_text LIKE '%👏%' UNION ALL "
                               "SELECT 'taken into the running Turn' FROM messages WHERE type='agent_initiated' AND content_text LIKE '%👏%'"),
                  30, "one emoji has become an input")[0][0]
    must(told("put 👏") == 0, f"one emoji has become an input and is not read yet: {where}")
    react(chat, first_answer, "✅")
    owed = rows("SELECT record_key FROM runtime_records WHERE record_type='reaction_owed'")
    vibe(NEW, "stop")
    must(len(owed) == 1 and told("put 👏") == told("put ✅") == 0, "way back with one emoji owed and one waiting")
    Model.go.set()

    up(OLD, "old-2")
    settled(150)
    time.sleep(8)
    settled()
    must(told("put 👏") == 1, f"old: the waiting one is told once ({told('put 👏')})")
    must(told("put ✅") == 0, "old: the owed one is not told yet")
    must(any(row["text"] == quoted["text"] for row in page(chat)), "old: the message that was sent with a quote stands there")
    sixth = say(chat, "Sixth tea. PLEASE ANSWER")
    heard(chat, sixth)
    settled()
    must(told(f"> Heard {first['number']}") == 1, "old: the partner still has the quote in what it remembers")
    vibe(OLD, "stop")

    up(NEW, "new-2")
    time.sleep(8)
    settled()
    seventh = say(chat, "Seventh tea. PLEASE ANSWER")
    heard(chat, seventh)
    settled()
    must(told(f"put ✅ {line}") == 1, f"new: the owed one is told once ({told(f'put ✅ {line}')})")
    must(told("put 👏") == 1, "new: the other one not again")
    stands = [worn(chat, each) for each in (first_answer, second_answer, third_answer, mine)]
    must(stands == ["✅", "🎉", "👏", "👍"], f"every emoji stands: {stands}")
    must("Heard" in ((next(row for row in page(chat) if row["id"] == quoted["id"]).get("quote") or {}).get("text") or ""), "the quote stands at its message")
    vibe(NEW, "stop")
    broken = [line for path in (HOME / "logs").glob("vibe_*.log") for line in path.read_text(errors="replace").splitlines()
              if "Reaction failed" in line or "Could not tell of a reaction" in line or "IntegrityError" in line]
    must(not broken, f"nothing of it in the logs {broken[:3]}")
    print("ALL OK" if not bad else f"FAILED: {len(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        code = main()
    except SystemExit as stop:
        print(f"BAD {stop}", flush=True)
        code = 1
    finally:
        for venv in (NEW, OLD):
            subprocess.run([f"{venv}/bin/vibe", "stop"], env=env(venv), capture_output=True, timeout=120)
    raise SystemExit(code)
