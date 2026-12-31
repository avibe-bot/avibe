"""The whole road on Windows: his question on the page, the real program, its own shell, the real `vibe send`, the real service, the page.

    python whole.py WORKDIR claude|codex|opencode|vibey        (run by the interpreter Avibe is installed for)

Only the model is a stand-in. It copies the command out of the prompt it was really given, as a model does, and puts Chinese words into it.
"""
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

BACKEND, SCRIPTS = sys.argv[2], Path(sys.executable).parent
VENV = str(SCRIPTS.parent)
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.argv = [sys.argv[0], VENV, VENV, sys.argv[1]]
import talk  # noqa: E402

HOME, WORK = talk.HOME, talk.WORK


def env(venv=None):
    """As on somebody's Windows: nothing that makes Python speak UTF-8 by itself."""
    kept = {key: value for key, value in os.environ.items() if key.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING", "PATH", "PATH_NOW", "PATH_WAS")}
    return {**kept, "PATH": f"{os.environ.get('VIBE_DIR') or SCRIPTS};{os.environ.get('PATH_NOW') or os.environ['PATH']}", "HOME": str(WORK / "home"), "USERPROFILE": str(WORK / "home"), "AVIBE_HOME": str(HOME),
            "VIBE_SHOW_RUNTIME_OFFLINE": "1", "VIBE_ASKILL_AUTO_UPDATE": "0", "VIBE_INSTALL_SKIP_ASKILL": "1", "VIBE_MODEL_HUB_ENABLED": "1", "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0",
            "VIBE_RIPGREP_OFFLINE": "1", "VIBE_VOICE_CODEC_OFFLINE": "1", "VIBE_CLOUDFLARED_OFFLINE": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "NO_PROXY": "127.0.0.1,localhost"}


def vibe(venv, *words):
    """Its output goes to a file: the service it starts would hold a pipe open."""
    out = WORK / "vibe.out"
    with out.open("wb") as file:
        done = subprocess.run([*(json.loads(os.environ.get("VIBE_CMD") or "0") or [str(SCRIPTS / "vibe.exe")]), *words], env=env(), cwd=WORK, stdout=file, stderr=file, stdin=subprocess.DEVNULL, timeout=300)
    if done.returncode:
        raise SystemExit(f"vibe {' '.join(words)}: {done.returncode}\n{out.read_text(encoding='utf-8', errors='replace')[-3000:]}")


def rows(sql, *args):
    with sqlite3.connect((HOME / "state/vibe.sqlite").as_uri() + "?mode=ro", uri=True, timeout=10) as conn:
        return conn.execute(sql, args).fetchall()


talk.env, talk.vibe, talk.rows = env, vibe, rows
sys.argv = [sys.argv[0], str(WORK), BACKEND]
import other  # noqa: E402
from talk import PORT, api, must, page, until, up  # noqa: E402,F401

other.env = talk.env = env
MODEL = other.MODEL
other.SHELLS["powershell"] = "command"
WORDS = "第一行：你好，世界\n第二行：「引号」和 $HOME、100%\n第三行：Ünïcödé 👍 done?"
SECOND = "改过的话：可以吗？"
now, said_by_shell = {}, []


def shown():
    """The command as the prompt shows it, and the prompt's place for the words."""
    everything = "\n".join(other.blocks(now.get("system"))) + "\n" + "\n".join(text for message in now["messages"] for text in other.texts(message))
    found = re.findall(r"to write there:\n(.*?\nyour words\n.*?)\n(?:Your|An input)", everything, re.S)
    return found[-1] if found else None


def command(address, words, extra=""):
    form = shown()
    if form is None:
        return "echo no-command-in-the-prompt"
    if BACKEND == "vibey" and "MSG_END" in form:  # A version whose prompt shows a here-document: a model writes what its PowerShell takes.
        form = "@'\nyour words\n'@ | " + form.partition(" <<")[0]
    return re.sub(r"vibe send \S+/50433", lambda _: f"vibe send {extra}{address}", form).replace("your words", words)


def answer(messages):
    if os.environ.get("REQUESTS"):
        return None
    last = messages[-1]
    said = "\n".join(other.texts(last)) if last["role"] == "user" else ""
    raw = json.dumps(last["content"], ensure_ascii=False)
    if "tool_result" in raw:
        said_by_shell.append(raw[-500:])
        print("    the shell:", ascii(raw[-300:]), flush=True)
    asked = "\n".join(text for message in messages for text in other.texts(message) if message["role"] == "user")
    refs = re.findall(r"\[Topic ((?:ses\w+|main)/\d+)", asked)
    if not refs:
        return None
    ref = refs[-1]
    latest = asked.rpartition("[Topic")[2]
    if "tool_result" in raw:
        if "question marks" in raw and "RAW" in latest:
            return command(ref, WORDS)
        if "EDIT" in latest and "Sent as" in raw:  # In the same Turn: once he has written below it, it stands.
            return command(re.findall(r"Sent as (\S+/\d+)", raw)[-1], SECOND, "--edit ")
        return None
    if "PLEASE ANSWER" in said:
        return command(ref, WORDS)
    if "PLEASE LONG" in said:
        return (f"$p = Start-Process ping -ArgumentList '-n','300','127.0.0.1' -PassThru -WindowStyle Hidden; \"$PID $($p.Id)\" | Set-Content -Encoding ascii '{WORK / 'pids.txt'}'; "
                "ping -n 300 127.0.0.2")
    if "PLEASE REACT" in said:
        return f"vibe send --react 👍 {ref}"
    if "PLEASE EDIT" in said:
        return command(ref, "先写一版。")
    if "PLEASE TODO" in said:
        return command(ref, "要你选一个。", "--todo '选 A 还是 B' ")
    if "PLEASE PYTHON" in said:
        return 'echo "LAUNCHER=[$env:__PYVENV_LAUNCHER__]"; python -c "import sys; print(sys.prefix, sys.executable, sys._base_executable)"'
    if "PLEASE RAW" in said:  # As a model writes it that knows PowerShell and has not read closely.
        return f"@'\n{WORDS}\n'@ | vibe send {ref}" if "MSG_END" not in (shown() or "") else command(ref, WORDS)
    return None


class Stand(other.Other):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        self.rfile = __import__("io").BytesIO(raw)
        body = json.loads(raw)
        if body.get("messages") and body.get("tools"):
            keep = Path(os.environ["REQUESTS"])
            keep.mkdir(exist_ok=True)
            (keep / f"{len(list(keep.iterdir())):02}.json").write_bytes(raw)
        if body.get("messages") and body.get("tools"):
            now.clear()
            now.update(system=body.get("system"), messages=body["messages"])
        if body.get("messages") and body.get("tools") and self.allowed() and (blocks := next_step(body)):
            head = {"id": f"msg_{len(played):032}", "type": "message", "role": "assistant", "model": body["model"], "content": [], "stop_reason": None, "stop_sequence": None,
                    "usage": {"input_tokens": 9, "output_tokens": 1}}
            stop = "tool_use" if any(block["type"] == "tool_use" for block in blocks) else "end_turn"
            if not body.get("stream"):
                return self.send(200, json.dumps({**head, "content": blocks, "stop_reason": stop}).encode(), "application/json")
            events = [{"type": "message_start", "message": head}]
            for at, block in enumerate(blocks):
                tool = block["type"] == "tool_use"
                block = {key: block[key] for key in (("type", "id", "name", "input") if tool else ("type", "text"))}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])} if tool else {"type": "text_delta", "text": block["text"]}
                events += [{"type": "content_block_start", "index": at, "content_block": {**block, **({"input": {}} if tool else {"text": ""})}},
                           {"type": "content_block_delta", "index": at, "delta": delta}, {"type": "content_block_stop", "index": at}]
            events += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 8}}, {"type": "message_stop"}]
            return self.send(200, "".join(f"event: {each['type']}\ndata: {json.dumps(each)}\n\n" for each in events).encode(), "text/event-stream")
        super().do_POST()


other.answer = answer


def only_commands(chat):
    """Does a command of Vibey, and one of a Watch, start at all on this installation?"""
    heard = []

    def plain(messages):
        last = messages[-1]
        said = "\n".join(other.texts(last)) if last["role"] == "user" else ""
        raw = json.dumps(last["content"], ensure_ascii=False)
        heard.append(said)
        if "tool_result" in raw:
            said_by_shell.append(raw[-400:])
            return None
        return "echo hello-$(1+1)" if "PLEASE COMMAND" in said else None

    other.answer = plain
    other.say(chat, "PLEASE COMMAND")
    until(lambda: said_by_shell, 120, "the command has ended")
    must("hello-2" in said_by_shell[-1], f"Vibey runs a command: {ascii(said_by_shell[-1])}")
    other.idle(chat)
    vibe(VENV, "watch", "add", "--session-id", chat, "--name", "w", "--shell", "echo watched-it", "--message", "The watch is over.")
    try:
        until(lambda: any("The watch is over." in each for each in heard), 90, "the Watch comes back")
    except SystemExit:
        pass
    came = [each for each in heard if "atch" in each]
    must(any("watched-it" in each for each in came), f"a Watch runs its command: {ascii(came)[:900]}")
    vibe(VENV, "watch", "list", "--global")
    print("    the list:", ascii((WORK / "vibe.out").read_text(encoding="utf-8", errors="replace"))[:900], flush=True)


def a_stop(chat, name):
    """A command that has started a second program, and then his Stop: nothing of either is left."""
    import psutil

    pids = WORK / "pids.txt"
    pids.unlink(missing_ok=True)
    other.say(chat, "PLEASE LONG")
    until(lambda: pids.exists() and len(pids.read_text().split()) == 2, 90, "both run")
    both = [int(each) for each in pids.read_text().split()]
    tree = [p.pid for each in both if psutil.pid_exists(each) for p in [psutil.Process(each), *psutil.Process(each).children(recursive=True)]]
    must(all(map(psutil.pid_exists, both)) and len(set(tree)) >= 3, f"{name}: the shell, what it runs and what it started are there: {sorted(set(tree))}")
    api(f"sessions/{chat}/cancel", {})
    end = time.monotonic() + 25
    while time.monotonic() < end and any(map(psutil.pid_exists, tree)):
        time.sleep(0.5)
    left = [(p.pid, p.name(), p.cmdline()) for p in map(psutil.Process, filter(psutil.pid_exists, tree))]
    pings = [p.pid for p in psutil.process_iter() if p.name().lower() == "ping.exe"]
    must(not left and not pings, f"{name}: after his Stop none of them is left, within {25 - (end - time.monotonic()):.0f} s: {left} {pings}")
    other.idle(chat)


def ordinary_as_before(chat):
    """In 3.3.0 an ordinary chat on Windows answers in its last message. Its commands start too."""
    plain, before = other.answer, len(said_by_shell)

    def one_command(messages):
        raw = json.dumps(messages[-1]["content"], ensure_ascii=False)
        if "tool_result" in raw:
            said_by_shell.append(raw[-400:])
            return None
        return "echo hello-$(1+1)" if "PLEASE COMMAND" in "\n".join(other.texts(messages[-1])) else None

    other.answer = one_command
    at = len(page(chat))
    other.say(chat, "PLEASE COMMAND")
    until(lambda: len(page(chat)) > at + 1, 120, "it answers")
    other.idle(chat)
    got = [(row["author"], row["text"]) for row in page(chat)[at + 1:]]
    must(len(said_by_shell) > before and "hello-2" in said_by_shell[-1], f"an ordinary chat: its command runs: {ascii(said_by_shell[-1:])}")
    must(got == [("agent", other.FINAL)], f"an ordinary chat: it answers once: {ascii(got)}")
    other.answer = plain


def replay(chat):
    """The very commands real models wrote (``real.json``: a list of [who, command]), in the real shell: what does he read?"""
    said = json.loads((Path(__file__).resolve().parent / "real.json").read_text(encoding="utf-8"))
    for who, words in said:
        def exactly(messages, words=words):
            raw = json.dumps(messages[-1]["content"], ensure_ascii=False)
            if "tool_result" in raw:
                print("    the shell:", ascii(raw[-260:]), flush=True)
                return None
            refs = re.findall(r"\[Topic (main/\d+)", "\n".join(other.texts(messages[-1])))
            return re.sub(r"\bmain/\d+", refs[-1], words) if refs else None

        other.answer = exactly
        at = len(page(chat))
        other.say(chat, "你好")
        until(lambda: len(page(chat)) > at, 60, "his words stand there")
        time.sleep(3)
        other.idle(chat)
        got = [(row["author"], row["text"]) for row in page(chat)[at + 1:]]
        sent = got and got[0][0] == "agent" and got[0][1] != other.FINAL
        must(sent and len(got) == 1 and "�" not in got[0][1] and "??" not in got[0][1], f"REAL {who}: {ascii(words)[:200]} -> he reads {json.dumps(got, ensure_ascii=False)}")


def nothing_starts():
    """No command begins on this machine. He says hello, the model tries twice and ends with its slip: what does he read?"""
    api("sessions/main")
    api("sessions/ses_main", {"model": MODEL}, "PATCH")
    first, last = "你好！（第一次试）", "你好！有什么可以帮你？\n第二行：「引号」和 $HOME 👍"
    told, tries = [], []

    def hello(messages):
        raw = json.dumps(messages[-1]["content"], ensure_ascii=False)
        if "tool_result" in raw:
            told.append(raw)
            print("    the shell:", ascii(raw[-420:]), flush=True)
        refs = re.findall(r"\[Topic (main/\d+)", "\n".join(text for message in messages for text in other.texts(message)))
        if not refs or len(tries) == 2:
            return None
        tries.append(refs[-1])
        return command(refs[-1], (first, last)[len(tries) - 1])

    other.answer, other.FINAL = hello, "{}"
    seen = lambda: [(row["author"], row["text"]) for row in page("ses_main")]  # noqa: E731
    before = len(seen())
    other.say("ses_main", "你好")
    until(lambda: len(told) == 2, 120, "it has tried twice")
    other.idle("ses_main")
    time.sleep(3)
    got = seen()[before:]
    must(all("did not start" in each for each in told), f"no command starts here, so this walk shows something: {ascii(told)[:600]}")
    must(all("they are shown what your last" in each for each in told), "the model is told what becomes of its words")
    must(got == [("user", "你好"), ("agent", last)], f"he reads what the last one was to say, once: {ascii(got)}")
    must([row[0] for row in rows("SELECT terminal_outcome FROM session_turns ORDER BY created_at DESC LIMIT 1")] == ["completed"], "the Turn has come to its end")
    vibe(VENV, "stop")
    up(VENV, "the service again")
    must(seen()[before:] == got, f"and once after a restart too: {ascii(seen()[before:])}")


STEPS = json.loads((Path(__file__).resolve().parent / "steps.json").read_text(encoding="utf-8")).get(BACKEND) or []
played = []


def next_step(body):
    """What a real model said to this very request in an earlier run, block for block, for the chat of this one. None: nothing is left."""
    refs = re.findall(r"\[Topic (ses\w+)/(\d+)", "\n".join(text for message in body["messages"] for text in other.texts(message)))
    raw = json.dumps(body["messages"][-1]["content"], ensure_ascii=False)
    if "tool_result" in raw:
        print("    its tools said:", ascii(raw[-900:]), flush=True)
    if not refs or len(played) >= len(STEPS):
        return None

    def here(value):
        if isinstance(value, dict):
            return {key: here(each) for key, each in value.items()}
        return re.sub(r"\bses(?!sion)[a-z0-9]{10}\b", refs[-1][0], value) if isinstance(value, str) else value

    played.append(STEPS[len(played)])
    return [here(block) for block in played[-1] if block["type"] in ("text", "tool_use")]


def a_question(chat):
    """One question of his. Whatever its program asks the model is kept, whole; what a real model answered to it is played back
    (``steps.json``: {program: [blocks of the first answer, of the second, …]}), and its own shell runs it."""
    other.FINAL = "{}"
    at = len(page(chat))
    other.say(chat, os.environ["QUESTION"])
    until(lambda: len(page(chat)) > at, 60, "his words stand there")
    time.sleep(3)
    other.idle(chat, 200)
    got = [(row["author"], row["text"]) for row in page(chat)[at + 1:]]
    print(f"HE READS {json.dumps(got, ensure_ascii=False)}", flush=True)
    print("THE TITLE", json.dumps(rows("SELECT title FROM agent_sessions WHERE id = ?", chat), ensure_ascii=False), flush=True)
    if STEPS:
        must(len(played) == len(STEPS), f"{BACKEND}: every step of the real model was asked for: {len(played)} of {len(STEPS)}")
        wrote = [found for step in STEPS for block in step if block["type"] == "tool_use" for value in block["input"].values()
                 for found in re.findall(r"@'\r?\n(.*?)\r?\n'@ \| vibe send|vibe send \S+ <<'\w+'\n(.*?)\n\w+(?:\n|$)", str(value), re.S)]
        words = ["".join(each).partition("\n---\n")[0].strip() for each in wrote]
        must([row[1].partition("\n---\n")[0].strip() for row in got] == words and words, f"{BACKEND}: he reads word for word what the real model wrote: {json.dumps(words, ensure_ascii=False)}")


def program_of():
    if BACKEND == "claude":
        import claude_agent_sdk
        return str(next((Path(claude_agent_sdk.__file__).parent / "_bundled").glob("claude*")))
    return shutil.which(BACKEND, path=env()["PATH"])


def the_chat(chat, name):
    def his(words, seconds=180):
        at = len(page(chat))
        other.say(chat, words)
        until(lambda: len(page(chat)) > at, 150, "his words stand there")
        time.sleep(3)
        other.idle(chat, seconds)
        return [(row["author"], row["text"]) for row in page(chat)[at + 1:]]

    got = his("茶。PLEASE ANSWER")
    print("    prompt shows:", ascii(shown()), flush=True)
    must(got == [("agent", WORDS)], f"{name}: a Chinese answer of three lines stands there as it was written, once: {ascii(got)}")
    must((got := his("表情。PLEASE REACT")) == [], f"{name}: an emoji is no message: {ascii(got)}")
    mine = [row for row in page(chat) if row["author"] == "user"][-1]
    must("👍" in json.dumps(mine.get("reactions") or [], ensure_ascii=False), f"{name}: and stands on his message: {ascii(mine.get('reactions'))}")
    got = his("待办。PLEASE TODO")
    must(got == [("agent", "要你选一个。")], f"{name}: a to-do's message: {ascii(got)}")
    keep = json.dumps(rows("SELECT * FROM message_todos"), ensure_ascii=False, default=str)
    must("选 A 还是 B" in keep, f"{name}: and its line on the list: {ascii(keep)[:300]}")
    got = his("改一下。PLEASE EDIT")
    must(got == [("agent", SECOND)], f"{name}: a message is changed in its place: {ascii(got)}")
    before = len(said_by_shell)
    got = his("管道。PLEASE RAW")
    must(got == [("agent", WORDS)], f"{name}: piped without a word on the encoding, he still reads the words: {ascii(got)}")
    print("    refused first:", any("question marks" in each for each in said_by_shell[before:]), flush=True)
    if BACKEND == "vibey":
        his("看看。PLEASE PYTHON")
        must("LAUNCHER=[]" in said_by_shell[-1], f"{name}: its commands do not hear of Avibe's environment: {ascii(said_by_shell[-1])}")
    got = his("只写了。")
    must(got == [("agent", other.FINAL)], f"{name}: an answer that was only written is shown to him: {ascii(got)[:200]}")


def main():
    for folder in (WORK / "home", HOME, WORK / "project"):
        folder.mkdir(parents=True)
    seed = talk.SEED
    if BACKEND != "vibey":
        program = program_of()
        print(f"== {BACKEND}: {subprocess.run([program, '--version'], capture_output=True, text=True, env=env()).stdout.strip()} {program}", flush=True)
        seed = seed.replace("c.save(", f"c.agents.{BACKEND}.enabled = True; c.agents.{BACKEND}.cli_path = {program!r}; c.save(")
    threading.Thread(target=talk.ThreadingHTTPServer(("127.0.0.1", PORT), Stand).serve_forever, daemon=True).start()
    subprocess.run([sys.executable, "-c", seed], env=env(), cwd=WORK, check=True, timeout=120)
    up(VENV, "the service")
    api("models/runtime/install", {})
    until(lambda: api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 240, "the engine is there")
    until(lambda: talk.model_source() or True, 240, "the stand-in is a source")
    if BACKEND != "vibey":
        source = api("models/sources")["sources"][0]
        api(f"models/agents/{BACKEND}/mode", {"mode": "hub"}, "PATCH")
        row = {"id": MODEL, "origin": "manual"}
        if BACKEND == "opencode":
            api("models/agents/opencode/sources", {"order": [source["id"]]}, "PUT")
            row.update(supports_reasoning=True, reasoning_efforts=["high"], native_protocol="anthropic")
        old = api(f"models/agents/{BACKEND}/models")["agent"].get("catalog_models") or []
        if MODEL not in {each.get("id") for each in old}:
            api(f"models/agents/{BACKEND}/models", {"baseline": old, "models": [*old, row]}, "PUT")
        api(f"models/agents/{BACKEND}/chain?model={MODEL}", {"hops": [{"source_id": source["id"], "model_id": MODEL}]}, "PUT")
    project = api("projects", {"folder_path": str(WORK / "project")})
    project = project.get("project", project)["id"]
    api("agents", {"name": "other", "backend": BACKEND, "model": MODEL, "system_prompt": "Short."})
    chat = api("sessions", {"project_id": project, "agent_name": "other", "model": MODEL})["id"]
    if os.environ.get("REQUESTS"):
        a_question(chat)
    elif os.environ.get("NOTHING_STARTS"):
        nothing_starts()
    elif os.environ.get("ONLY_HELLO"):
        api("sessions/main")
        api("sessions/ses_main", {"model": MODEL}, "PATCH")
        plain = other.answer

        def hello(messages):
            raw_ = json.dumps(messages[-1]["content"], ensure_ascii=False)
            if "tool_result" in raw_:
                print("    the shell:", ascii(raw_[-300:]), flush=True)
                return None
            refs = re.findall(r"\[Topic ((?:ses\w+|main)/\d+)", "\n".join(other.texts(messages[-1])))
            return command(refs[-1], "你好！") if refs else None

        other.answer = hello
        for final in ("你好！有什么可以帮你？", "{}"):
            other.FINAL = final
            for where in ("ses_main", chat):
                at = len(page(where))
                other.say(where, "你好")
                until(lambda: len(page(where)) > at, 60, "his words stand there")
                time.sleep(3)
                other.idle(where)
                print(f"HELLO {where[:8]} | the model ends with {ascii(final)} | he sees {ascii([(r['author'], r['text']) for r in page(where)[at:]])}", flush=True)
    elif os.environ.get("ONLY_COMMANDS"):
        only_commands(chat)
    elif os.environ.get("PARTNER_ONLY"):
        ordinary_as_before(chat)
    else:
        the_chat(chat, f"{BACKEND}, an ordinary chat")
    if BACKEND == "vibey" and not (os.environ.get("REQUESTS") or os.environ.get("ONLY_COMMANDS") or os.environ.get("ONLY_HELLO") or os.environ.get("NOTHING_STARTS")):
        api("sessions/main")
        api("sessions/ses_main", {"model": MODEL}, "PATCH")
        if (Path(__file__).resolve().parent / "real.json").exists():
            replay("ses_main")
        else:
            the_chat("ses_main", "a partner")
            a_stop("ses_main", "a partner")
    if not os.environ.get("VIBE_CMD"):  # The App's own command stops only what the App has started.
        vibe(VENV, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


if __name__ == "__main__":
    try:
        code = main()
    except (SystemExit, Exception) as stop:
        print(f"BAD {type(stop).__name__} {stop}", flush=True)
        code = 1
    finally:
        try:
            vibe(VENV, "stop")
        except BaseException:
            pass
    os._exit(code)
