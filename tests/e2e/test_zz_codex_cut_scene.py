"""The real Codex through the Model Hub, while the provider cuts its answer (avibe-bot/avibe#6972). What stands in the chat, how often did the command run?

The provider is the prober's ``replay6972.py`` (real GPT answers, his sum is checked), which calls Codex's own shell here.
Asked from the start again, it gives the whole answer, or the whole call once more: the worst that a real model can do.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from tests.e2e.row_evidence import kept
from tests.e2e.row_windows import left_over
from tests.e2e.test_model_hub_refused_key import PROGRAMS, _Chat, _ok
from tests.e2e.test_model_hub_runtime import _engine_app
from tests.e2e.test_model_hub_sources import _create_source
from tests.e2e.test_zz_restart_command_scene import _tool

pytestmark = pytest.mark.e2e_model_hub
SUM = "b59593e34440054387b71c10b88d58e11ce841177fa7298fa378f6e4937d8660"
CASES = {  # word, the command, seconds between a finished call and the cut
    "text-zh": ("CASE-TEXT-ZH", None, 0), "text-en": ("CASE-TEXT-EN", None, 0), "text-closed": ("CASE-CLOSE-ZH", None, 0),
    "call-quick": ("CASE-TOOL-DONE", "echo start >> {0}; echo end >> {0}; echo 14", 0),
    "call-ran": ("CASE-TOOL-DONE", "echo start >> {0}; echo end >> {0}; echo 14", 2),
    "call-slow": ("CASE-TOOL-DONE", "echo start >> {0}; sleep 3; echo end >> {0}; echo 14", 0),
    "call-closed": ("CASE-TOOL-CLOSE", "echo start >> {0}; echo end >> {0}; echo 14", 0),
    "arguments": ("CASE-TOOL-ARGS", "echo start >> {0}; echo end >> {0}; echo 14", 0),
    "stop": ("CASE-TEXT-ZH", None, 0),
    "stop-closed": ("CASE-CLOSE-ZH", None, 0),  # Pressed 5 s after the connection broke.
    "every-time": ("CASE-TEXT-ZH", None, 0),  # The provider never gets to the end.
    "backup": ("CASE-CLOSE-ZH", None, 0),  # Row 4 of rc46: the first source breaks off every answer, a second one is ready.
}


def _provider(command, gap, log):
    source = (Path(__file__).with_name("replay6972.py")).read_text()
    assert hashlib.sha256(source.encode()).hexdigest() == SUM
    tape, here, seen = ModuleType("replay6972"), threading.local(), []
    for old, new in (("args = json.dumps(dict(command=text))", "args = SHELL(text)[1]"), ("name='bash'", "name=SHELL(text)[0]")):
        assert old in source
        source = source.replace(old, new)
    exec(compile(source, "replay6972.py", "exec"), tape.__dict__)

    def shell(text):
        name = _tool(here.body)
        return name, json.dumps({"exec_command": {"cmd": text, "yield_time_ms": 30000}, "shell": {"command": ["bash", "-lc", text]},
                                 "shell_command": {"command": text}}.get(name, {"command": text}))

    hold, held, every, healthy, broke = threading.Event(), threading.Event(), threading.Event(), threading.Event(), []
    plan, ending, note = tape.plan, tape.ending, tape.Handler.note

    def word_closed(body):
        return "CASE-CLOSE" in json.dumps(body.get("input"), ensure_ascii=False)

    def noted(handler, **facts):
        if facts.get("streamed") == "broken off":
            broke.append(round(time.time(), 2))  # The last piece is out, the connection breaks now.
        return note(handler, **facts)

    tape.Handler.note = noted

    def planned(body):
        here.body = body
        case, step, what, end = plan(body)
        if case and every.is_set():
            step, what, end = "cut again", ("text", tape.PARTS["TEXT-ZH"][0]), "reported" if word_closed(body) is False else "break"
        if case and healthy.is_set():
            step, what, end = "the backup, whole", ("text", tape.PARTS["CLOSE-ZH"][-1]), "whole"
        if case:
            seen.append({"at": round(time.time(), 2), "step": step, "ends": end, "partial kept": any(
                item.get("role") == "assistant" and "慢慢" in tape.words(item) for item in body.get("input") or [] if isinstance(item, dict))})
            if hold.is_set() and len(seen) > 1 and not held.is_set():
                held.set()
                time.sleep(20)
        return case, step, what, end

    def cut(end, count):
        here.gap = gap if end == "reported" else 0
        return ending(end, count)

    write = tape.sse

    def sse(event, count):
        if event["type"] == "error" and getattr(here, "gap", 0):
            time.sleep(here.gap)
        return write(event, count)

    tape.plan, tape.ending, tape.sse, tape.SHELL, tape.COUNT, tape.MODEL, tape.Handler.log = planned, cut, sse, shell, command, "mock-model", str(log)
    server = ThreadingHTTPServer(("127.0.0.1", 0), tape.Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return SimpleNamespace(tape=tape, server=server, url=f"http://127.0.0.1:{server.server_port}", seen=seen, hold=hold, held=held, every=every, healthy=healthy, broke=broke)


@pytest.mark.parametrize("time_", range(1, 1 + int(os.environ.get("TIMES", "1"))), ids=lambda n: f"run{n}")
@pytest.mark.parametrize("name", list(CASES))
def test_codex_cut(tmp_path, model_hub_app_factory, mock_llm_upstream, name, time_):
    word, command, gap = CASES[name]
    log, effects = tmp_path / "gateway.jsonl", tmp_path / "effects.txt"
    provider, label = _provider((command or "").format(effects), gap, tmp_path / "replay.jsonl"), f"{name} run{time_}"

    def prepare(app):
        app.env.update(AVIBE_E2E_GATEWAY_LOG=str(log))
        Path(app.env["CODEX_HOME"]).mkdir(parents=True, exist_ok=True)
        if node := shutil.which("node"):
            app.env["PATH"] = os.pathsep.join((app.env["PATH"], str(Path(node).parent)))

    def show(key, value):
        print("CUT", label, "|", key, "|", json.dumps(value, ensure_ascii=False), flush=True)

    with _engine_app(model_hub_app_factory, before_start=prepare) as app, kept(app, label):
        chat = _Chat(app, mock_llm_upstream, PROGRAMS["codex"], log)
        # From here on the source is the tape.
        moved = app.client.patch(f"/api/models/sources/{chat.source['id']}", {"base_url": f"{provider.url}/v1"})
        assert moved.status == 200, moved.json()
        backup = None
        if name == "backup":
            provider.every.set()
            backup = _provider("", 0, tmp_path / "backup.jsonl")
            backup.healthy.set()
            second, _ = _create_source(app, mock_llm_upstream, protocol="openai_responses", nonce="scn_01j5w8z7p4n6q2rb", display_name="Backup",
                                       extra={"base_url": f"{mock_llm_upstream.url}/v1"})
            assert app.client.patch(f"/api/models/sources/{second['id']}", {"base_url": f"{backup.url}/v1"}).status == 200
            _ok(app.client.put(f"/api/models/agents/codex/chain?model={chat.program.model}", {"hops": [
                {"source_id": chat.source["id"], "model_id": "mock-model"}, {"source_id": second["id"], "model_id": "mock-model"}]}))

        def db(sql, *values):
            with sqlite3.connect(f"file:{app.avibe_home / 'state' / 'vibe.sqlite'}?mode=ro", uri=True, timeout=20) as conn:
                return conn.execute(sql, values).fetchall()

        def page():
            return [(r["type"], r["text"] or "") for r in _ok(app.client.get(f"/api/sessions/{chat.id}/messages?tail=1"))["messages"]]

        def turns():
            return db("select state, terminal_outcome, settled_by from session_turns where session_id = ? order by created_at", chat.id)

        def until(true, seconds, what):
            end = time.time() + seconds
            while not true():
                assert time.time() < end, what
                time.sleep(0.05)

        if name == "stop":
            provider.hold.set()
        if name == "every-time":
            provider.every.set()
        sent = time.time()
        _ok(app.client.post(f"/api/sessions/{chat.id}/messages", {"text": f"{word}, go on."}), 202)
        if name.startswith("stop"):
            if name == "stop":
                until(provider.held.is_set, 60, "the program or the gateway asks again after the cut")
            else:
                until(lambda: provider.seen, 60, "it is asked")
                time.sleep(5)
                assert len(provider.seen) == 1, "it was asked again before the press"
            time.sleep(1)
            show("page before the press", page())
            pressed = time.time()
            answer = app.client.post(f"/api/sessions/{chat.id}/cancel", {})
            show("the press", [answer.status, answer.json(), round(time.time() - pressed, 2)])
            until(lambda: turns()[0][0] == "terminal", 5, "the Turn ends by the first press")
            show("ended after", round(time.time() - pressed, 1))
            provider.hold.clear()
            _ok(app.client.post(f"/api/sessions/{chat.id}/messages", {"text": "and now something else"}), 202)
            until(lambda: len(turns()) == 2 and turns()[1][0] == "terminal", 60, "the next message is answered")
        else:
            until(lambda: turns() and turns()[0][0] == "terminal", 120, "the Turn ends")
        show("over after", round(time.time() - sent, 1))
        time.sleep(5)  # A command left behind would still write.
        told, asked = page(), chat.requests()
        ran = effects.read_text().split() if effects.exists() else []
        show("page", told)
        show("every row", db("select type, substr(content_text, 1, 200) from messages where session_id = ? order by created_at", chat.id))
        show("turns", turns())
        show("asked by codex", [{"status": r.get("status")} for r in asked if not r.get("title")])
        show("asked at the provider", provider.seen)
        show("ran", ran)
        left = left_over(str(effects))
        asks = sorted([*provider.seen, *(backup.seen if backup else [])], key=lambda each: each["at"])
        gaps = [round(min((a["at"] for a in asks if a["at"] >= cut_at), default=9e9) - cut_at, 2) for cut_at in provider.broke]
        show("seconds from a break to the next request", gaps)
        parts = provider.tape.PARTS[word.removeprefix("CASE-")] if command is None else provider.tape.PARTS["TOOL"]
        whole = parts[-1] if word == "CASE-CLOSE-ZH" else "".join(parts)
        if name == "backup":
            show("asked at the backup", backup.seen)
            _ok(app.client.post(f"/api/sessions/{chat.id}/messages", {"text": "CASE-CLOSE-ZH, once more."}), 202)
            again = time.time()
            until(lambda: len(turns()) == 2 and turns()[1][0] == "terminal", 60, "the next message is answered")
            show("the next message", [page()[-1][0], len(page()[-1][1]), round(time.time() - again, 1), "first source asked", len(provider.seen), "backup asked", len(backup.seen)])
            assert told == [("user", f"{word}, go on."), ("result", whole)], "the answer of the backup stands there, whole, once"
            assert page()[-1] == ("result", whole) and gaps and max(gaps) <= 1.5 and len(provider.seen) == 1
            return
        if name.endswith("closed"):
            assert gaps and max(gaps) <= 1.5, "it goes on within a second"
        if name == "every-time":
            show("notices", db("select type, content_text, substr(metadata_json, 1, 600) from messages where session_id = ? and type not in ('user')", chat.id))
            assert len(told) == 2 and told[1][0] == "notify", "one sentence, once"
            return
        if name.startswith("stop"):
            assert turns()[0][1:] == ("canceled", "stopped") and turns()[1][1] == "completed"
            # The tape still finds the word in the history, so the next message gets the whole answer.
            assert told[-2:] == [("user", "and now something else"), ("result", whole)] and not [text for kind, text in told if kind == "notify"]
            return
        assert told == [("user", f"{word}, go on."), ("result", whole)], "the answer stands once, whole, and nothing else"
        assert turns() == [("terminal", "completed", "terminal_result")]
        if command:
            assert ran == ["start", "end"] and not left, "the command ran once"
