"""Row 2 of 3.3.0 on Windows: a home made by 3.2.14, its partner asked, then updated, asked again, back, and up.

    python up14.py OLD_VENV NEW_VENV WORKDIR
"""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time

OLD, NEW, WORK_ = sys.argv[1:4]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.argv = [sys.argv[0], OLD, NEW, WORK_]
import talk  # noqa: E402

HOME, WORK = talk.HOME, talk.WORK


def env(venv):
    kept = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING", "PATH", "PATH_NOW")}
    return {**kept, "PATH": f"{Path(venv) / 'Scripts'};{os.environ.get('PATH_NOW') or os.environ['PATH']}", "HOME": str(WORK / "home"), "USERPROFILE": str(WORK / "home"), "AVIBE_HOME": str(HOME),
            "VIBE_SHOW_RUNTIME_OFFLINE": "1", "VIBE_ASKILL_AUTO_UPDATE": "0", "VIBE_INSTALL_SKIP_ASKILL": "1", "VIBE_MODEL_HUB_ENABLED": "1", "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0",
            "VIBE_RIPGREP_OFFLINE": "1", "VIBE_VOICE_CODEC_OFFLINE": "1", "VIBE_CLOUDFLARED_OFFLINE": "1", "NO_PROXY": "127.0.0.1,localhost"}


def vibe(venv, *words):
    out = WORK / "vibe.out"
    with out.open("wb") as file:
        done = subprocess.run([str(Path(venv) / "Scripts/vibe.exe"), *words], env=env(venv), cwd=WORK, stdout=file, stderr=file, stdin=subprocess.DEVNULL, timeout=300)
    if done.returncode:
        raise SystemExit(f"vibe {' '.join(words)}: {done.returncode}\n{out.read_text(encoding='utf-8', errors='replace')[-2500:]}")


def rows(sql, *args):
    with sqlite3.connect((HOME / "state/vibe.sqlite").as_uri() + "?mode=ro", uri=True, timeout=10) as conn:
        return conn.execute(sql, args).fetchall()


talk.env, talk.vibe, talk.rows = env, vibe, rows
from talk import MODEL, PORT, api, must, page, until, up  # noqa: E402

WORDS = "你好！我在。"
#: Word for word what the walk of 52930108947 sends, and what the real models wrote.
KIT = ("$p = Join-Path $env:TEMP ('avibe_reply_' + [guid]::NewGuid().ToString('N') + '.txt'); [System.IO.File]::WriteAllText($p, '%s', [System.Text.UTF8Encoding]::new($false)); "
       "& vibe send $env:AVIBE_SESSION_ID --text-file $p; Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue")
LOOK = '"SESSION=[$env:AVIBE_SESSION_ID] CALL=[$($env:AVIBE_SPEECH_CALL.Length)]"; (Get-Command vibe -All -ErrorAction SilentlyContinue | ForEach-Object Source); vibe version'
form, heard = ["prompt"], []


def answer(messages):
    last = messages[-1]
    raw = json.dumps(last["content"], ensure_ascii=False)
    said = "\n".join(talk.texts(last)) if last["role"] == "user" else ""
    if "tool_result" in raw:
        print("    the shell:", ascii(raw)[:1200], flush=True)
        heard.append(raw)
        return {"final": '{"doing": {}}'}
    if "has been told nothing" in said:
        print("    THE LINE CAME", flush=True)
        return {"final": '{"doing": {}}'}
    if "PLEASE LOOK" in said:
        return LOOK
    if "PLEASE" not in said:
        return {"final": "Done."}
    found = re.findall(r"\[Topic (\S+/\d+)", said)
    if not found:  # The way of 3.2.14: its last message is the answer.
        return {"final": WORDS}
    return KIT % WORDS if form[0] == "kit" else f"@'\n{WORDS}\n'@ | vibe send {found[-1]}"


talk.answer = answer


class Stand(talk.Handler):
    """The shell of Vibey is called powershell there."""

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        for tool in body.get("tools") or ():
            if tool.get("name") == "powershell":
                tool["name"] = "bash"
        raw = json.dumps(body).encode()
        self.rfile = __import__("io").BytesIO(raw)
        self.headers.replace_header("Content-Length", str(len(raw)))
        super().do_POST()

    def send(self, status, body, kind):
        super().send(status, body.replace(b'"name": "bash"', b'"name": "powershell"') if b"tool_use" in body else body, kind)


def his(chat, words):
    at = len(page(chat))
    api(f"sessions/{chat}/messages", {"text": words, "metadata": {"client_message_id": os.urandom(6).hex()}})
    until(lambda: len(page(chat)) > at, 60, "his words stand there")
    time.sleep(3)

    def rest():
        state = api(f"sessions/{chat}/turn-state")
        return state["foreground"] == "idle" and not state["in_flight"] and not state["pending_input_count"]
    until(rest, 180, "the Turn has ended")
    time.sleep(2)
    until(rest, 180, "the Turn has ended")
    return [(row["author"], row["type"], row["text"]) for row in page(chat)[at + 1:]]


def main():
    for folder in (WORK / "home", HOME, WORK / "project"):
        folder.mkdir(parents=True)
    threading.Thread(target=talk.ThreadingHTTPServer(("127.0.0.1", PORT), Stand).serve_forever, daemon=True).start()
    subprocess.run([str(Path(OLD) / "Scripts/python.exe"), "-c", talk.SEED], env=env(OLD), cwd=WORK, check=True, timeout=120)
    up(OLD, "3.2.14")
    engine = lambda: api("models/runtime/status")["runtime"]["status"].get("health") == "ok"  # noqa: E731
    api("models/runtime/install", {})
    until(engine, 240, "the engine is there")
    until(lambda: talk.model_source() or True, 240, "the stand-in is a source")
    api("sessions/main")
    api("sessions/ses_main", {"model": MODEL}, "PATCH")
    project = api("projects", {"folder_path": str(WORK / "project")})
    project = project.get("project", project)["id"]
    chat = api("sessions", {"project_id": project, "agent_name": "vibey", "model": MODEL})["id"]
    answered = lambda got: [text for who, kind, text in got if who == "agent"] == [WORDS]  # noqa: E731
    for where in ("ses_main", chat):
        got = his(where, "Old. PLEASE ANSWER")
        must(answered(got), f"3.2.14, {where[:8]}: {ascii(got)}")
    vibe(OLD, "stop")
    for leg, venv in (("3.3.0", NEW), ("3.2.14 again", OLD), ("3.3.0 again", NEW)):
        up(venv, leg)
        until(engine, 240, "its engine is there")
        if venv == NEW:
            his("ses_main", "PLEASE LOOK")
        for form[0] in (("kit", "prompt") if venv == NEW else ("prompt",)):
            got = his("ses_main", f"{leg}, {form[0]}. PLEASE ANSWER")
            must(answered(got), f"{leg}, main, the {form[0]}'s command: {ascii(got)}")
        got = his(chat, f"{leg}. PLEASE ANSWER")
        must(answered(got), f"{leg}, an ordinary chat: {ascii(got)}")
        vibe(venv, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


try:
    code = main()
except (SystemExit, Exception) as stop:
    print(f"BAD {type(stop).__name__} {stop}", flush=True)
    code = 1
finally:
    for each in (NEW, OLD):
        try:
            vibe(each, "stop")
        except BaseException:
            pass
os._exit(code)
