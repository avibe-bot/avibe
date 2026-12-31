"""The very first words on a new home go into a new topic of the partner. Real service, stand-in model.

    python fresh.py VENV WORKDIR topic|main        (run by VENV's python)
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

VENV, WORK_, FIRST = sys.argv[1:4]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.argv = [sys.argv[0], VENV, VENV, WORK_]
import talk  # noqa: E402
from talk import HOME, WORK, api, must, page, rows, until, up, vibe  # noqa: E402

_plain = talk.env
talk.env = env = lambda venv: {**_plain(venv), "PATH": f"{venv}/bin:{os.environ['PATH']}", "NO_PROXY": "127.0.0.1,localhost"}


def answer(messages):
    last = messages[-1]
    said = "\n".join(talk.texts(last)) if last["role"] == "user" else ""
    found = re.findall(r"\[Topic (\S+?)/(\d+)", said)
    return f"vibe send {found[-1][0]}/{found[-1][1]} <<'M'\nHeard {found[-1][1]}.\nM" if found and "PLEASE" in said else {"final": "{}"}


talk.answer = answer


def how_it_stands(chat):
    for sql in ("SELECT id, state, backend, created_at, terminal_outcome, substr(terminal_evidence_json,1,300) FROM session_turns ORDER BY created_at",
                "SELECT id, session_id, state, priority, turn_id, substr(delivery_history_json,1,300) FROM message_deliveries ORDER BY submitted_at",
                "SELECT id, scope_id, agent_backend, model, visibility, archived_at FROM agent_sessions"):
        try:
            for row in rows(sql):
                print("      ", row, flush=True)
        except Exception as error:
            print("      ", type(error).__name__, error, flush=True)


def main():
    for folder in (WORK / "home", HOME):
        folder.mkdir(parents=True)
    threading.Thread(target=talk.ThreadingHTTPServer(("127.0.0.1", talk.PORT), talk.Handler).serve_forever, daemon=True).start()
    subprocess.run([f"{VENV}/bin/python", "-c", talk.SEED], env=env(VENV), cwd=WORK, check=True, timeout=60)
    up(VENV, FIRST)
    until(lambda: talk.model_source() or True, 240, "the stand-in is a source")
    if FIRST == "main":
        api("sessions/main")
        chat = "ses_main"
    else:
        # As the page does it: it loads, which makes the partner; "+", the partner, the words. Nobody has spoken in the main chat.
        api("sessions/main")
        if FIRST == "topic-model":
            api("sessions/ses_main", {"model": talk.MODEL}, "PATCH")
        chat = api("sessions", {"partner": "main", "project_id": None})["id"]
    print("    begun in", chat, flush=True)
    api(f"sessions/{chat}/messages", {"text": "First tea. PLEASE ANSWER", "metadata": {"client_message_id": "one"}})
    begun = time.monotonic()
    while time.monotonic() - begun < 75 and not any(row["author"] == "agent" for row in page(chat)):
        time.sleep(0.5)
    got = [(row["author"], row["type"], row["text"]) for row in page(chat)]
    must(any(a == "agent" and (t or "").startswith("Heard") for a, _, t in got), f"{FIRST}: answered after {time.monotonic() - begun:.0f} s: {got}")
    print("    state", api(f"sessions/{chat}/turn-state") if chat != "ses_main" else "", flush=True)
    if talk.bad:
        how_it_stands(chat)
        print("    asked", len(talk.Model.asked), flush=True)
    vibe(VENV, "stop")
    return 1 if talk.bad else 0


try:
    code = main()
except (SystemExit, Exception) as stop:
    print(f"BAD {type(stop).__name__} {stop}", flush=True)
    code = 1
finally:
    subprocess.run([f"{VENV}/bin/vibe", "stop"], env=env(VENV), capture_output=True, timeout=120)
os._exit(code)
