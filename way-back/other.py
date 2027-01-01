"""Another backend, its real program, speaks by `vibe send`: a real service, a stand-in model.

    python other.py WORKDIR claude|codex|opencode        (run by the interpreter Avibe is installed for)
"""
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time

BACKEND, _, SCENE = sys.argv[2].partition("-")
sys.argv = [sys.argv[0], str(Path(sys.executable).parent.parent), str(Path(sys.executable).parent.parent), sys.argv[1]]
sys.path.insert(0, str(Path(__file__).parent))
import talk  # noqa: E402
from talk import HOME, NEW, PORT, WORK, api, must, page, rows, until, up, vibe  # noqa: E402

_plain = talk.env


def env(venv):
    """The same clean one, and what keeps a hosted service offline and finds the engine."""
    more = {key: os.environ[key] for key in ("VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH", "NO_PROXY") if key in os.environ}
    return {**_plain(venv), **more, "VIBE_MODEL_HUB_ENABLED": "1", "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0", "VIBE_TMUX_OFFLINE": "1", "VIBE_GIT_OFFLINE": "1",
            "VIBE_RIPGREP_OFFLINE": "1", "VIBE_VOICE_CODEC_OFFLINE": "1", "VIBE_CLOUDFLARED_OFFLINE": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1", **({"OPENCODE_DISABLE_DEFAULT_PLUGINS": "1"} if SCENE == "old" else {}),
            "PATH": f"{NEW}/bin:{os.environ['PATH']}"}


talk.env = env

MODEL = talk.MODEL = "claude-sonnet-4-6"
#: So long that the Web would keep a copy of it for everybody, if it were text beside the work.
FINAL = 'The final message. ' + 'It goes on and on. ' * 40 + 'Here it ends.'
BESIDE = 'First I look around. ' + 'Then I look again. ' * 40
results, systems = [], []
asked = []  # Every request of the program: all texts it was given, in order.
#: What each program calls its shell, and the command in it.
SHELLS = {"bash": "command", "exec_command": "cmd", "shell_command": "command", "shell": "command"}


def texts(message):
    content = message["content"]
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    return [block["text"] for block in blocks if block["type"] == "text"]


def background(messages):
    """What it does when it starts something in the background, and when that is done."""
    last = messages[-1]
    raw = json.dumps(last["content"], ensure_ascii=False)
    texts_ = [text for message in messages if message["role"] == "user" for text in texts(message)]
    chat = next((found[0] for text in texts_ if (found := re.findall(r"\[Topic (ses\w+)", text))), None)
    asked.append(texts_)
    results.append(raw[-700:])
    said = "\n".join(texts(last)) if last["role"] == "user" else ""
    # What it was told last: only under the new way does it know that command.
    speaks = next(("[Topic ses" in text for text in reversed(texts_) if "[Topic ses" in text or "[Now: " in text and "Nobody reads" not in text), False)
    if net := re.findall(r"Nobody reads the final message\. To say this to the user: vibe send ([^\]]+)\]", said):
        nets.append(net[-1])
        wrote = [found for text in texts_[-6:] for found in re.findall(r"\bmute\w+", text)]
        if wrote and wrote[-1] in ("mutelook1", "mutelook2"):
            return None  # Not yet: nothing to tell him.
        return f"vibe send {net[-1]} <<'M'\nIt was only written: {wrote[-1] if wrote else '?'}.\nM" if SCENE == "bgnet" else None
    notified = "<task-notification>" in raw or "task-notification" in said
    if notified and (look := re.findall(r"mutelook(\d)", raw)) and int(look[-1]) < 3:  # "Tell me when": it looks again by itself.
        looks.append(int(look[-1]) + 1)
        return {"command": f"sleep 12; echo mutelook{looks[-1]} is built", "description": f"build mutelook{looks[-1]}", "run_in_background": True}
    if "running in background" in raw and any("task-notification" in text and "mutelook" in text for text in texts_[-2:]):
        return None
    if ("<task-notification>" in raw or "task-notification" in said) and re.search(r"mute\w", raw):
        return None  # It writes what came out, and sends nothing.
    if ("<task-notification>" in raw or "task-notification" in said) and speaks:
        which = re.findall(r"(short|long|alone|script|switch|other)", raw)
        return f"vibe send {chat} <<'M'\nDone in the background: {which[-1] if which else '?'}.\nM"
    if work := re.findall(r"PLEASE SERVE (\w+) (\d+)", said):
        name, seconds = work[-1]
        return {"command": f"sleep {seconds}; touch {WORK}/ran-{name}; echo {name} is built", "description": f"build {name}", "run_in_background": True}
    if "running in background" in raw and chat and "PLEASE SERVE quiet" not in "\n".join(texts_[-3:]):
        return f"vibe send {chat} <<'M'\nStarted.\nM"
    if re.findall(r"\[Topic ses", said) and "PLEASE ANSWER" in said:
        return f"vibe send {chat} <<'M'\nHeard: {said.strip().splitlines()[-1][:40]}\nM"
    return None


nets, looks, raws = [], [], []
giver_of, chat_of = [], []


def the_table(chat, project):
    """What works in this program, one real try each; nothing is switched."""
    def his(words, answer, seconds=120):
        at = len(page(chat))
        say(chat, words)
        until(lambda: any((row["text"] or "").startswith(answer) and row["author"] == "agent" for row in page(chat)[at:]), seconds, words)
        idle(chat)
        return page(chat)[at:]

    def row_of(name, ok, what):
        print(f"ROW {BACKEND} | {name} | {'yes' if ok else 'NO'} | {str(what)[:300]}", flush=True)

    def tried(name, work):
        try:
            row_of(name, *work())
        except BaseException as error:
            row_of(name, False, f"{type(error).__name__}: {error} | last {results[-1:]} | page {[(r['author'], r['type'], (r['text'] or '')[:90]) for r in page(chat)[-4:]]}")
            idle(chat, 150)

    def buttons():
        new = his("Button tea. PLEASE BUTTONS", "Which one?")
        row = next(each for each in new if (each["text"] or "").startswith("Which one?"))
        return bool(row.get("quick_replies") or (row.get("metadata") or {}).get("quick_replies") or "Yes" in json.dumps(row)), {k: row.get(k) for k in ("text", "quick_replies", "metadata")}

    def file():
        new = his("File tea. PLEASE FILE", "Here:")
        row = next(each for each in new if (each["text"] or "").startswith("Here:"))
        return "/api/media/" in row["text"], row["text"]

    def todo():
        say(chat, "Todo tea. PLEASE TODO")
        time.sleep(5)
        idle(chat, 150)
        kept = rows("SELECT count(*) FROM message_todos WHERE session_id=?", chat)[0][0]
        return kept == 1, f"{kept} kept; the command said {[each for each in results if 'todo' in each or 'to-do' in each][-1:]}"

    def waits():
        giver = api("sessions", {"project_id": project, "agent_name": "giver", "model": MODEL})["id"]
        giver_of[:], chat_of[:] = [giver], [chat]
        say(giver, "PLEASE HOLD")
        until(lambda: rows("SELECT count(*) FROM session_matters WHERE session_id=? AND ended IS NULL", giver)[0][0] == 1, 90, "the giver has it in hand")
        his("Slip tea. PLEASE SLIP", "I wait for it.")
        held = rows("SELECT count(*) FROM session_matters WHERE session_id=? AND name='cake'", chat)[0][0]
        waiting = rows("SELECT count(*) FROM session_waits WHERE session_id=?", chat)[0][0]
        row_of("closing slip", held == 1, f"{held} in hand, {waiting} waits; shown: {[r['text'][:60] for r in page(chat) if '\"doing\"' in (r['text'] or '')]}")
        say(giver, "PLEASE END")
        until(lambda: any((r["text"] or "").startswith("It is built.") for r in page(chat)), 120, "it is woken and tells him")
        return True, "woken by the end, with its own note"

    def forgot():
        at = len(page(chat))
        say(chat, "Nothing tea.")
        time.sleep(4)
        idle(chat, 150)
        return True, f"asked {len(nets)} times; shown {[(r['author'], (r['text'] or '')[:60]) for r in page(chat)[at:]]}"

    for name, work in (("speaks by itself", lambda: (bool(his("First tea. PLEASE ANSWER", "Heard: First")), "")), ("buttons", buttons), ("file from the Agent", file),
                       ("to-do", todo), ("waits for others", waits), ("an end without a word", forgot)):
        tried(name, work)
    vibe(NEW, "stop")


def answer(messages):
    if SCENE in ("bg", "bgnet"):
        return background(messages)
    last = messages[-1]
    said = "\n".join(texts(last)) if last["role"] == "user" else ""
    asked.append([text for message in messages if message["role"] == "user" for text in texts(message)])
    results.append(json.dumps(last["content"], ensure_ascii=False)[-700:])
    if SCENE == "seen":
        raws.append(json.dumps(last["content"], ensure_ascii=False))
        if "And beside it?" in raws[-1]:
            time.sleep(4)  # A model thinks for a while: so long he can see that it has read him.
    topic = re.findall(r"\[Topic (ses\w+/\d+)", said)  # With its number, or nothing is said at all.
    letter = re.findall(r"\[Harness: message from (ses\w+/\d+)", said)
    if net := re.findall(r"Nobody reads the final message\. To say this to the user: vibe send ([^\]]+)\]", said):
        nets.append(net[-1])
        last_tea = next((text for text in reversed(asked[-1]) if " tea." in text), "")
        return f"vibe send {net[-1]} <<'M'\nWhat I wrote.\nM" if "Written tea." in last_tea or "Watched tea." in last_tea else None
    if "PLEASE NAP" in said:  # The service dies meanwhile, and the answer is only written.
        return "sleep 45"
    if topic and "PLEASE WATCH" in said:
        return (f"vibe watch add --session-id {topic[-1].partition('/')[0]} --name built --shell 'sleep 8; echo built' --message 'It is built.' >/dev/null && "
                f"vibe send {topic[-1]} <<'M'\nStarted.\nM")
    if "PLEASE WAIT" in said:
        return "sleep 25"
    if topic and "PLEASE THEN" in said:  # The service starts again meanwhile.
        return f"sleep 45; vibe send {topic[-1]} <<'M'\nHeard after it.\nM"
    if topic and "PLEASE LATE" in said:  # Left over after a Stop, if nobody ends it.
        return f"sleep 12; vibe send {topic[-1]} <<'M'\nToo late.\nM"
    if topic and "PLEASE TODO" in said:
        return f"vibe send {topic[-1]} --todo <<'M'\nPick a date.\nM"
    if topic and "PLEASE BUTTONS" in said:
        return f"vibe send {topic[-1]} <<'M'\nWhich one?\n\n---\n[Yes] | [No]\nM"
    if topic and "PLEASE FILE" in said:
        return f"echo hello > {WORK}/note.txt; vibe send {topic[-1]} <<'M'\nHere: [note.txt](file://{WORK}/note.txt)\nM"
    if topic and "PLEASE SLIP" in said:
        return f"vibe send {topic[-1]} <<'M'\nI wait for it.\nM"
    if woken := re.findall(r"build is there, tell him: (ses\w+)", said):
        return f"vibe send {woken[-1]} <<'M'\nIt is built.\nM"
    if topic and "PLEASE" in said:
        ref = topic[-1]
        if "PLEASE CHANGE" in said:
            return (f"out=$(vibe send {ref} <<'M'\nFirst draft.\nM\n); echo \"$out\"; mine=$(echo \"$out\" | grep -o 'ses[a-z0-9]*/[0-9]*' | head -1); "
                    f"vibe send --edit $mine <<'M'\nBetter words.\nM\nvibe send --react 👍 {ref}")
        return f"vibe send {ref} <<'M'\nHeard: {said.strip().splitlines()[-1][:40]}\nM"
    if letter and "PLEASE" in said:
        return f"vibe send {letter[-1]} <<'M'\nIt is done.\nM"
    return None


class Other(talk.Handler):
    """The same stand-in, for a program with a shell of its own name."""

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        self.rfile = __import__("io").BytesIO(raw)
        body = json.loads(raw)
        if not self.path.split("?")[0].endswith("/messages") or not body.get("messages"):
            self.path = self.path.split("?")[0]
            return super().do_POST()
        if not self.allowed():
            return None
        shell = next((tool for tool in body.get("tools") or () if tool.get("name", "").lower() in SHELLS), None)
        if body.get("tools") and not shell:
            print("    no shell among:", [tool.get("name") for tool in body["tools"]], flush=True)
        if shell:
            systems.append(body.get("system"))
        command = answer(body["messages"]) if shell else None
        final = FINAL if shell else "A title"
        heard = "\n".join(asked[-1][-2:]) if asked else ""
        if shell and SCENE == "table" and not command:
            if "PLEASE SLIP" in heard and giver_of:
                final = json.dumps({"doing": {"cake": "waiting for the build"}, "next": {"build": {"after": f"{giver_of[0]}/build", "message": f"build is there, tell him: {chat_of[0]}"}}})
            elif "PLEASE HOLD" in heard:
                final = json.dumps({"doing": {"build": "going on"}})
            elif "PLEASE END" in heard:
                final = json.dumps({"doing": {"build": {"done": "it is built"}}})
            else:
                final = "{}"
        if command:
            has = (shell.get("input_schema") or {}).get("properties") or {}
            key = SHELLS[shell["name"].lower()]
            given = command if isinstance(command, dict) else {key: ["bash", "-lc", command] if (has.get(key) or {}).get("type") == "array" else command, **({"description": "speak"} if "description" in has else {}),
                     **({"yield_time_ms": 30000} if "yield_time_ms" in has else {})}
        parts = [{"type": "text", "text": BESIDE}, {"type": "tool_use", "id": "toolu_" + secrets.token_hex(8), "name": shell["name"], "input": given}] if command else [
            {"type": "text", "text": final}]
        stop = "tool_use" if command else "end_turn"
        head = {"id": "msg_" + secrets.token_hex(8), "type": "message", "role": "assistant", "model": body["model"], "content": [],
                "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 9, "output_tokens": 1}}
        if not body.get("stream"):
            return self.send(200, json.dumps({**head, "content": parts, "stop_reason": stop}).encode(), "application/json")
        events = [{"type": "message_start", "message": head}]
        for at, part in enumerate(parts):
            empty = {**part, "input": {}} if part["type"] == "tool_use" else {**part, "text": ""}
            delta = ({"type": "input_json_delta", "partial_json": json.dumps(part["input"])} if part["type"] == "tool_use"
                     else {"type": "text_delta", "text": part["text"]})
            events += [{"type": "content_block_start", "index": at, "content_block": empty}, {"type": "content_block_delta", "index": at, "delta": delta},
                       {"type": "content_block_stop", "index": at}]
        events += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 8}}, {"type": "message_stop"}]
        if not command and any("PLEASE SLOW" in text for text in (asked[-1] if asked else [])[-2:]):
            # It writes its last answer slowly, so that his next words come while it writes.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            words = parts[0]["text"].split(" ")
            slow = [*events[:2], *({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": word + " "}} for word in words), *events[-3:]]
            for each in slow:
                self.wfile.write(f"event: {each['type']}\ndata: {json.dumps(each)}\n\n".encode())
                self.wfile.flush()
                time.sleep(8 / len(slow))
            return None
        try:
            self.send(200, "".join(f"event: {each['type']}\ndata: {json.dumps(each)}\n\n" for each in events).encode(), "text/event-stream")
        except OSError:
            pass


def idle(chat, seconds=120):
    def at_rest():
        state = api(f"sessions/{chat}/turn-state")
        return state["foreground"] == "idle" and not state["in_flight"] and not state["pending_input_count"]
    until(at_rest, seconds, "the Turn has ended")
    time.sleep(2)
    until(at_rest, seconds, "the Turn has ended")


def seen(chat):
    """Every row the page shows, whatever it is."""
    return [(row["author"], row["text"]) for row in page(chat)]


def say(chat, words):
    api(f"sessions/{chat}/messages", {"text": words, "metadata": {"client_message_id": secrets.token_hex(8)}})


def told(words):
    return sum(line.count(words) for text in (asked[-1] if asked else []) for line in text.splitlines())


def lines(words):
    """The lines above the input with these words, as the program was given them."""
    for texts_ in reversed(asked):
        for text in reversed(texts_):
            if words in text:
                return text.split(words)[0].strip().splitlines()
    return []


def blocks(system):
    return [system] if isinstance(system, str) else [each.get("text", "") for each in system or []]


def the_prompt(chat, project):
    """What of the system prompt changes from one request to the next, where nobody has changed anything; and whether a chat that
    exists gets changed instructions."""
    import difflib
    import hashlib
    folder = WORK / "project"
    git = lambda *words: subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", *words], cwd=folder, capture_output=True, text=True)  # noqa: E731
    git("init", "-q")
    (folder / "one.txt").write_text("one")
    if SCENE == "prompt2":  # What a real prompt holds: Bots, Agents, Skills, instruction files.
        for name in ("zeta", "alpha", "mid", "beta"):
            api("agents", {"name": name, "backend": BACKEND if name == "beta" else "vibey", "model": MODEL, "system_prompt": f"I am {name}.", "description": f"Does {name}"})
        for name in ("Woodpecker", "Cheese", "Product"):
            vibe(NEW, "bot", "create", "--name", name, "--role", f"Leads {name}")
        for name in ("tea", "bread", "zest"):
            home = folder / ".agents" / "skills" / name
            home.mkdir(parents=True)
            (home / "SKILL.md").write_text(f"---\nname: {name}\ndescription: How to make {name}\n---\nMake {name}.\n")
        (folder / "AGENTS.md").write_text("Speak plainly.\n")
        (folder / "CLAUDE.md").write_text("Be exact.\n")
    git("add", "."), git("commit", "-qm", "one")
    chat = api("sessions", {"project_id": project, "agent_name": "other", "model": MODEL})["id"]
    seen_before = None

    def ask(words, what):
        nonlocal seen_before
        since = len(systems)
        before = len(page(chat))
        say(chat, words)
        until(lambda: len(page(chat)) >= before + 2, 150, words)
        idle(chat)
        for system in systems[since:]:
            now = blocks(system)
            print(f"    {what}: {[hashlib.sha256(text.encode()).hexdigest()[:8] for text in now]} {[len(text) for text in now]}", flush=True)
            if seen_before and now != seen_before:
                for old, new in zip(seen_before, now):
                    for line in list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0))[2:14]:
                        print("        ", line[:200], flush=True)
            seen_before = now

    for n in range(5 if SCENE == "prompt" else 10):
        ask(f"Question {n}.", "the same")
        if SCENE == "prompt2" and n == 0:
            text = "\n".join(seen_before)
            print("    it holds:", {word: word in text for word in ("woodpecker", "zeta", "bread", "Speak plainly", "Be exact")}, flush=True)
    print("    lines with a date or a time:", [line[:160] for text in seen_before for line in text.splitlines() if re.search(r"20\d\d-\d\d|[Tt]oday|current date|\b\d\d:\d\d\b", line)], flush=True)
    (folder / "two.txt").write_text("two")
    ask("Question 5.", "a new file")
    git("add", "."), git("commit", "-qm", "two")
    ask("Question 6.", "a commit")
    vibe(NEW, "stop")
    up(NEW, "the service, started again")
    ask("Question 7.", "after a restart")
    (folder / "three.txt").write_text("three")
    vibe(NEW, "stop")
    up(NEW, "the service, started again")
    ask("Question 8.", "after a new file and a restart")
    ask("Question 9.", "the same")
    agent = next(each for each in api("agents")["agents"] if each["name"] == "other")
    vibe(NEW, "agent", "update", "other", "--system-prompt", "Be brief. TEA IS GREEN.")
    ask("Question 10.", "changed instructions")
    must(any("TEA IS GREEN" in text for text in seen_before), f"changed instructions reach a chat that exists ({agent['name']})")
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


def in_the_background(chat):
    """S4 and S5 of the gate deputy: what is running beside the Turns, and what he hears of it."""
    def show(what, since):
        print(f"    {what}:", json.dumps([(row["type"], (row["text"] or "")[:70]) for row in page(chat)[since:]], ensure_ascii=False), flush=True)
        print("      its commands heard:", [each[-260:] for each in results if "room" in each or "Sent as" in each or "Not sent" in each][-4:], flush=True)
        print("      Turns:", rows("SELECT id, state, terminal_outcome, substr(terminal_evidence_json,1,60) FROM session_turns WHERE session_id=? ORDER BY created_at DESC LIMIT 3", chat), flush=True)

    def done(name):
        return (WORK / f"ran-{name}").exists()

    say(chat, "Alone. PLEASE SERVE alone 20")
    until(lambda: ("agent", "Started.") in seen(chat), 120, "it has started it")
    since = len(seen(chat))
    until(lambda: done("alone"), 90, "it is built")
    time.sleep(45)
    show("S4, alone", since)
    must([text for _, text in seen(chat)[since:]].count("Done in the background: alone.") == 1 and not any(text == FINAL for _, text in seen(chat)[since:]), "S4: he hears of it exactly once, alone")

    since = len(seen(chat))
    say(chat, "Two. PLEASE SERVE long 150")
    until(lambda: [text for _, text in seen(chat)[since:]].count("Started.") == 1, 120, "the long one runs")
    say(chat, "And. PLEASE SERVE short 15")
    until(lambda: [text for _, text in seen(chat)[since:]].count("Started.") == 2, 120, "the short one runs")
    until(lambda: done("short"), 90, "the short one is built")
    time.sleep(45)
    show("S4, beside a second one", since)
    must([text for _, text in seen(chat)[since:]].count("Done in the background: short.") == 1 and not any(text == FINAL for _, text in seen(chat)[since:]), "S4: he hears of it exactly once, beside another")
    until(lambda: done("long"), 200, "the long one is built")
    time.sleep(45)
    show("S4, the second one", since)
    must([text for _, text in seen(chat)[since:]].count("Done in the background: long.") == 1, "S4: and of the other one, once")

    since = len(seen(chat))
    say(chat, "Then. PLEASE SERVE script 60")
    until(lambda: [text for _, text in seen(chat)[since:]].count("Started.") == 1, 120, "it runs")
    time.sleep(3)
    plain = {key: value for key, value in env(NEW).items() if key != "AVIBE_SESSION_ID"}
    asked_by = subprocess.run([f"{NEW}/bin/vibe", "send", chat], input="A script asks. PLEASE TELL", env=plain, cwd=WORK, capture_output=True, text=True, timeout=60)
    print("    a script:", asked_by.stdout.strip(), asked_by.stderr.strip(), flush=True)
    time.sleep(90)
    show("S5, a script in between", since)
    must(done("script"), "S5: what runs in the background goes on when a script asks in between")

    since = len(seen(chat))
    say(chat, "Last. PLEASE SERVE switch 60")
    until(lambda: [text for _, text in seen(chat)[since:]].count("Started.") == 1, 120, "it runs")
    vibe(NEW, "bot", "speaking", f"+{BACKEND}", "off")
    say(chat, "After the switch.")
    time.sleep(90)
    show("S5, the switch in between", since)
    must(done("switch"), "S5: and when the switch is turned")

    # The other way round: started the old way, the switch turned on, his next words.
    since = len(seen(chat))
    say(chat, "Again. PLEASE SERVE quiet 60")
    until(lambda: [text for _, text in seen(chat)[since:]].count(FINAL) == 1, 120, "the old way: its final message")
    vibe(NEW, "bot", "speaking", f"+{BACKEND}", "on")
    before = len(seen(chat))
    say(chat, "How is it? PLEASE ANSWER")
    until(lambda: len(seen(chat)) >= before + 2, 120, "he is answered")
    idle(chat)
    answers = [text for who, text in seen(chat)[before + 1:] if who == "agent" and not text.startswith(BESIDE[:20])]
    show("the switch on, meanwhile", before)
    must(len(answers) == 1, f"switched on while it works in the background: he is answered exactly once: {[text[:40] for text in answers]}")
    until(lambda: done("quiet"), 90, "and that goes on")
    time.sleep(20)
    say(chat, "And now? PLEASE ANSWER")
    until(lambda: ("agent", "Heard: And now? PLEASE ANSWER") in seen(chat), 120, "once it is over, the new way")
    idle(chat)
    must(True, "the background work went on, and after it the switch took effect")

    # A server that never ends: the way back is the switch and a restart.
    say(chat, "Serve. PLEASE SERVE forever 3000")
    until(lambda: seen(chat)[-1] == ("agent", "Started."), 120, "it runs")
    idle(chat)
    vibe(NEW, "bot", "speaking", f"+{BACKEND}", "off")
    vibe(NEW, "stop")
    up(NEW, "the service, started again with the switch off")
    before = len(seen(chat))
    say(chat, "The way back?")
    until(lambda: ("agent", FINAL) in seen(chat)[before:], 150, "the old way: its final message")
    idle(chat)
    show("the way back", before)
    must([text for who, text in seen(chat)[before:] if who == "agent" and text == FINAL] == [FINAL], "the switch and a restart bring the old way back")
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


def the_net_in_the_background(chat):
    def heard(name):
        return [text for who, text in seen(chat) if who == "agent"].count(f"It was only written: {name}.")

    say(chat, "One. PLEASE SERVE mutealone 15")
    until(lambda: ("agent", "Started.") in seen(chat), 120, "it has started it")
    until(lambda: heard("mutealone"), 120, "what it only wrote about its background work comes back")
    time.sleep(20)
    must(heard("mutealone") == 1, f"alone: he reads it once: {[text[:60] for _, text in seen(chat)]}")
    say(chat, "Two. PLEASE SERVE other 100")
    until(lambda: [text for _, text in seen(chat)].count("Started.") == 2, 120, "a second one runs")
    say(chat, "Three. PLEASE SERVE mutebeside 15")
    until(lambda: [text for _, text in seen(chat)].count("Started.") == 3, 120, "and a third")
    until(lambda: heard("mutebeside"), 90, "the same beside a command that goes on")
    must(heard("mutebeside") == 1 and not (WORK / "ran-other").exists(), "beside another: he reads it once, and the other one still runs")
    until(lambda: (WORK / "ran-other").exists(), 200, "which ends by itself")
    until(lambda: any("Done in the background: other." in text or "background" in text for _, text in seen(chat)[-2:]), 60, "and is told of")
    # "Tell me when it is green": twice it finds nothing and looks again from its own Turn, then it only writes the answer.
    say(chat, "Four. PLEASE SERVE mutelook1 12")
    until(lambda: heard("mutelook3"), 200, "what it wrote at the third look comes back to him who had asked")
    time.sleep(25)
    must(heard("mutelook3") == 1 and looks == [2, 3] and not heard("mutelook1") and not heard("mutelook2"), f"he reads the answer once, and nothing of the looks before: {looks} {[text[:60] for _, text in seen(chat)][-5:]}")
    must(not any("Nobody reads" in str(row) for row in page(chat)) and not any(text == FINAL for _, text in seen(chat)[2:]), "the line stands in no chat, and no final message")
    print("    nets:", nets, flush=True)
    print("    in the end:", json.dumps(seen(chat), ensure_ascii=False)[:3000], flush=True)
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


def is_told_that_nothing_is_shown():
    """In what really left for the model. Only Claude Code's own prompt says the opposite, so only there the sentence stands."""
    system = json.dumps(systems[-1], ensure_ascii=False)
    return "Elsewhere this prompt says that text you output is displayed to the user. In Avibe it is not" in system


def the_net(chat, project):
    base = len(seen(chat))
    say(chat, "Written tea.")
    until(lambda: ("agent", "What I wrote.") in seen(chat), 120, "what it only wrote comes back, and it says it")
    idle(chat)
    must(seen(chat)[base:] == [("user", "Written tea."), ("agent", "What I wrote.")] and len(nets) >= 1, f"an answer that was only written is said after all, once: {seen(chat)[base:]}")
    must(is_told_that_nothing_is_shown() is (BACKEND == "claude"), "the prompt it was really given says that what it writes is not displayed" if BACKEND == "claude" else "nothing about a display it was never told of")
    number = next(row["number"] for row in page(chat) if row["text"] == "Written tea.")
    must(set(nets) == {f"{chat}/{number}"}, f"the line names his message: {nets}")
    must(not any("Nobody reads" in str(row) for row in page(chat)), "the line stands in no chat")
    def turns():
        return rows("SELECT count(*) FROM session_turns WHERE session_id=? AND state='terminal'", chat)[0][0]
    count = turns()
    say(chat, "Quiet tea.")
    until(lambda: turns() >= count + 2, 120, "it is asked once")
    time.sleep(25)
    must(turns() == count + 2 and seen(chat)[-1] == ("user", "Quiet tea."), f"and once only, where it has nothing to say: {turns() - count}")
    count = turns()
    giver = api("sessions", {"project_id": project, "agent_name": "giver", "model": MODEL})["id"]
    subprocess.run([f"{NEW}/bin/vibe", "send", chat, "--no-reply"], input="For your information.", env={**env(NEW), "AVIBE_SESSION_ID": giver}, cwd=WORK, capture_output=True, text=True, timeout=60)
    until(lambda: turns() > count, 120, "it has read the letter")
    time.sleep(20)
    must(turns() == count + 1, f"after a letter that needs no word it may be silent: {turns() - count}")
    vibe(NEW, "bot", "speaking", f"+{BACKEND}", "off")
    say(chat, "Last tea.")
    until(lambda: seen(chat)[-1] == ("agent", FINAL), 120, "the old way again")
    idle(chat)
    count = turns()
    time.sleep(15)
    must(turns() == count, "and no line there")
    must(not is_told_that_nothing_is_shown(), "nor that sentence")
    print("    in the end:", json.dumps(seen(chat), ensure_ascii=False), flush=True)
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


def when_is_it_read(chat):
    """His words that join a running Turn: eyes that wait until the program takes them in, then read, and that no later than its model has them."""
    say(chat, "Joining tea. PLEASE WAIT")
    until(lambda: any("Joining tea." in text for text in asked[-1]), 60, "it is at work")
    say(chat, "And beside it? PLEASE ANSWER")
    begun, states, had = time.monotonic(), [], None
    while time.monotonic() - begun < 120:
        row = next((each for each in page(chat) if (each["text"] or "").startswith("And beside it?")), None)
        state = "not there" if row is None else next((each for each in ("over", "waits", "read") if row.get("seen_" + each)), "taken" if row.get("seen_at") else "no eyes")
        if had is None and any("And beside it?" in raw for raw in raws):
            had = time.monotonic() - begun
        if not states or states[-1][1] != state:
            states.append((round(time.monotonic() - begun, 1), state))
        if state == "over" or any(text.startswith("Heard: And beside") for _, text in seen(chat)) and had and time.monotonic() - begun > had + 6:
            break
        time.sleep(0.2)
    print(f"    its model had it after {had and round(had, 1)} s; the eyes: {states}", flush=True)
    print("    in the request:", next((raw[max(0, raw.find("And beside it?") - 260):][:420] for raw in raws if "And beside it?" in raw), None), flush=True)
    read = next((at for at, state in states if state == "read"), None)
    must(read is not None and had is not None and -2 < read - had < 3, f"{BACKEND}: they are read when the model has them: {read} against {had}")
    must(any(state in ("waits", "not there") for at, state in states if had and at < had), f"{BACKEND}: and not before: {states}")
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


def the_net_behind_a_watch(chat):
    """He asks for something that takes long. The Watch it made brings the end, and the report is only written."""
    base = len(seen(chat))
    say(chat, "Watched tea. PLEASE WATCH")
    until(lambda: ("agent", "Started.") in seen(chat), 120, "it says that it has begun")
    until(lambda: ("agent", "What I wrote.") in seen(chat), 150, "the report comes back, and it says it")
    idle(chat)
    time.sleep(20)
    must([each for each in seen(chat)[base:] if each[0] != "harness"] == [("user", "Watched tea. PLEASE WATCH"), ("agent", "Started."), ("agent", "What I wrote.")] and len(nets) == 1, f"once, and nothing else: {seen(chat)[base:]} {nets}")
    number = next(row["number"] for row in page(chat) if row["text"] == "Watched tea. PLEASE WATCH")
    must(nets == [f"{chat}/{number}"], f"the line names what he asked: {nets}")
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


def the_net_over_a_restart(chat):
    """The service dies while it works, and its answer is only written: whatever becomes of that Turn, he hears of it once."""
    base = len(seen(chat))
    say(chat, "Written tea. PLEASE NAP")
    until(lambda: any("Written tea." in text for text in (asked[-1] if asked else [])), 90, "it is at work")
    time.sleep(5)
    subprocess.run(["pkill", "-KILL", "-f", "target/main.py|/main.py"], capture_output=True, text=True)
    print("    left alive:", subprocess.run(["pgrep", "-af", f"{BACKEND}|main.py"], capture_output=True, text=True).stdout[:600], flush=True)
    up(NEW, "the service, started again after it died at work")
    time.sleep(75)
    idle(chat, 200)
    after = [(row["type"], (row["text"] or "")[:120]) for row in page(chat)[base:]]
    print("    after it:", after, nets, rows("SELECT state, terminal_outcome, settled_by, terminal_evidence_kind FROM session_turns WHERE session_id=? ORDER BY created_at", chat), flush=True)
    must(not any(FINAL[:30] in text or BESIDE[:20] in text for _, text in after), "no text of its own comes out")
    cut = [text for kind, text in after if kind == "notify"]  # Interrupted, or its model was gone with the service: he is told.
    must([text for _, text in after].count("What I wrote.") + len(cut) == 1, f"he hears once what it only wrote, or that the Turn was cut: {'cut' if cut else 'written'}")
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


def without_its_name(chat):
    """OpenCode before 1.1.50 cannot tell a command who calls it. Where does its word go, and what comes of it?"""
    base, at = len(page(chat)), len(asked)
    say(chat, "First tea. PLEASE ANSWER")
    for look in range(9):
        time.sleep(10)
        new = [(row["type"], row["author"], (row["text"] or "")[:60]) for row in page(chat)[base:]]
        turns = rows("SELECT count(*) FROM session_turns WHERE session_id=?", chat)[0][0]
        print(f"    after {10 * (look + 1)} s: {turns - 1} Turns, {len(asked) - at} requests, on the page: {new}", flush=True)
    print("    what the command said:", [each for each in results[-6:] if "ent as" in each or "ent." in each or "Not sent" in each][-2:], flush=True)
    must(sum(author == "user" for _, author, _ in new) == 1, "only his own words stand there as his")
    must(any(author == "agent" and not text.startswith(FINAL[:30]) or text.startswith(FINAL[:30]) for _, author, text in new), "he reads an answer")
    print(f"    the first question after the update: {turns - 1} Turns", flush=True)
    base, at, had = len(page(chat)), len(asked), turns
    say(chat, "Second tea. PLEASE ANSWER")
    time.sleep(40)
    new = [(row["type"], row["author"], (row["text"] or "")[:60]) for row in page(chat)[base:]]
    turns = rows("SELECT count(*) FROM session_turns WHERE session_id=?", chat)[0][0]
    must(turns == had + 1, f"from then on one question, one Turn: {turns - had}")
    must(new == [("user", "user", "Second tea. PLEASE ANSWER"), ("result", "agent", FINAL[:60])], f"and its final message is the answer, once: {new}")
    # The first Turn after the update: it begins before Avibe has seen the version.
    import sqlite3
    with sqlite3.connect(HOME / "state" / "vibe.sqlite", timeout=20) as db:
        gone = db.execute("DELETE FROM state_meta WHERE key LIKE 'speaks_by_send.tells%'").rowcount
    must(gone == 1, f"the version was noted: {gone}")
    base, at, had = len(page(chat)), len(asked), turns
    say(chat, "Third tea. PLEASE ANSWER")
    time.sleep(60)
    new = [(row["type"], row["author"], (row["text"] or "")[:60]) for row in page(chat)[base:]]
    print(f"    the first after the update: {rows('SELECT count(*) FROM session_turns WHERE session_id=?', chat)[0][0] - had} Turns, {len(asked) - at} requests; its command heard: {[each for each in results[-4:] if 'did not tell' in each][-1:]}", flush=True)
    must(new == [("user", "user", "Third tea. PLEASE ANSWER"), ("result", "agent", FINAL[:60])], f"he gets the answer once, not twice and not never: {new}")
    done = subprocess.run([f"{NEW}/bin/vibe", "send", chat], input="Mine", env={**env(NEW), "AVIBE_OPENCODE_CALLER_CONTEXT_PATH": "x"}, cwd=WORK, capture_output=True, text=True, timeout=60)
    must(done.returncode == 1 and "did not tell" in done.stderr, f"without a number it is not taken for his either: {done.stdout}{done.stderr}")
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


def main():
    for folder in (WORK / "home", HOME, WORK / "project"):
        folder.mkdir(parents=True)
    if BACKEND == "claude":
        import claude_agent_sdk
        program = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    else:
        program = Path(shutil.which(BACKEND))
    once, real = WORK / "cannot-start", program
    program = WORK / BACKEND
    program.write_text(f"#!/bin/bash\ncase \"$*\" in *--version*) ;; *) if [ -e {once} ]; then rm {once}; echo no >&2; exit 1; fi;; esac\nexec {real} \"$@\"\n")
    program.chmod(0o755)
    print(f"== {BACKEND}: {subprocess.run([str(program), '--version'], capture_output=True, text=True).stdout.strip()}", flush=True)
    threading.Thread(target=talk.ThreadingHTTPServer(("127.0.0.1", PORT), Other).serve_forever, daemon=True).start()
    seed = talk.SEED.replace("c.save(", f"c.agents.{BACKEND}.enabled = True; c.agents.{BACKEND}.cli_path = {str(program)!r}; c.save(")
    if SCENE == "seen":  # "Send into the running Turn", which is a setting of an ordinary chat.
        seed = seed.replace("c.save(", "c.ui.steer_session_messages = True; c.save(")
    subprocess.run([f"{NEW}/bin/python", "-c", seed], env=env(NEW), cwd=WORK, check=True, timeout=60)
    up(NEW, "the service")
    api("models/runtime/install", {})
    until(lambda: api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 90, "the engine is there")
    until(lambda: talk.model_source() or True, 240, "the stand-in is a source")
    source = api("models/sources")["sources"][0]
    api(f"models/agents/{BACKEND}/mode", {"mode": "hub"}, "PATCH")
    old = api(f"models/agents/{BACKEND}/models")["agent"].get("catalog_models") or []
    row = {"id": MODEL, "origin": "manual"}
    if BACKEND == "opencode":
        api("models/agents/opencode/sources", {"order": [source["id"]]}, "PUT")
        row.update(supports_reasoning=True, reasoning_efforts=["high"], native_protocol="anthropic")
        old = api("models/agents/opencode/models")["agent"].get("catalog_models") or []
    if MODEL not in {each.get("id") for each in old}:
        api(f"models/agents/{BACKEND}/models", {"baseline": old, "models": [*old, row]}, "PUT")
    api(f"models/agents/{BACKEND}/chain?model={MODEL}", {"hops": [{"source_id": source["id"], "model_id": MODEL}]}, "PUT")
    project = api("projects", {"folder_path": str(WORK / "project")})
    project = project.get("project", project)["id"]
    api("agents", {"name": "other", "backend": BACKEND, "model": MODEL, "system_prompt": "Short."})
    api("agents", {"name": "giver", "backend": "vibey", "model": MODEL, "system_prompt": "Short."})
    chat = api("sessions", {"project_id": project, "agent_name": "other", "model": MODEL})["id"]

    if SCENE == "table":
        return the_table(chat, project)
    for key in ("+every", "+slip"):  # On for everybody since 3.3.0; here the way over from the old one is looked at.
        vibe(NEW, "bot", "speaking", key, "off")
    say(chat, "Before the key.")
    until(lambda: ("agent", FINAL) in seen(chat), 120, "answered the old way")
    idle(chat)
    must(seen(chat) == [("user", "Before the key."), ("agent", FINAL)], "key off: its final message is the answer")
    if SCENE.startswith("prompt"):
        return the_prompt(chat, project)
    vibe(NEW, "bot", "speaking", "+every", "on")
    vibe(NEW, "bot", "speaking", f"+{BACKEND}", "on")

    if SCENE == "old":
        return without_its_name(chat)
    if SCENE == "bg":
        return in_the_background(chat)
    if SCENE == "net":
        return the_net(chat, project)
    if SCENE == "seen":
        return when_is_it_read(chat)
    if SCENE == "watchnet":
        return the_net_behind_a_watch(chat)
    if SCENE == "cutnet":
        return the_net_over_a_restart(chat)
    if SCENE == "bgnet":
        return the_net_in_the_background(chat)
    vibe(NEW, "stop")
    once.touch()
    up(NEW, "the service, and its program cannot be started once")
    say(chat, "First tea. PLEASE ANSWER")
    until(lambda: not once.exists(), 120, "a start has failed")
    time.sleep(15)
    print("    after the failed start:", json.dumps([(row["type"], row["text"][:160]) for row in page(chat)[2:]], ensure_ascii=False), flush=True)
    notice = next((row for row in page(chat) if row["type"] == "notify"), None)
    if notice and not any(text.startswith("Heard: First") for _, text in seen(chat)):
        api(f"sessions/{chat}/messages", {"retry_for": notice["id"]})  # He presses "try again".
    until(lambda: any(text.startswith("Heard: First") for _, text in seen(chat)), 120, "it speaks")
    idle(chat)
    said = [each for each in seen(chat)[2:] if each[1] != (notice or {}).get("text")]
    must(said == [("user", "First tea. PLEASE ANSWER"), ("agent", "Heard: First tea. PLEASE ANSWER")], f"it answers by its own command, and its final message is shown to nobody: {said}")
    numbers = rows("SELECT count(*) FROM agent_messages WHERE receiver_session_id=? AND sender_session_id IS NULL", chat)[0][0]
    must(numbers == 1, f"his words have one number, however often they were started: {numbers}")
    base = len(seen(chat))
    above = lines("First tea.")
    must(above[:1] == ["From now on you speak with `vibe send`. Your earlier final messages were shown."] and above[-1].startswith(f"[Topic {chat}"),
         f"above its first input the news and the line of facts: {above}")
    say(chat, "Second tea. PLEASE CHANGE")
    until(lambda: ("agent", "Better words.") in seen(chat), 120, "it changes its words")
    idle(chat)
    must(seen(chat)[base:] == [("user", "Second tea. PLEASE CHANGE"), ("agent", "Better words.")], f"it changes what it said: {seen(chat)[base:]}")
    asked_by = {row["text"]: row for row in page(chat)}
    must(asked_by["Second tea. PLEASE CHANGE"].get("reactions") and asked_by["Better words."].get("answers", asked_by["Second tea. PLEASE CHANGE"]["number"]) == asked_by["Second tea. PLEASE CHANGE"]["number"],
         f"it puts an emoji on his message by its number: {asked_by['Second tea. PLEASE CHANGE'].get('reactions')}")
    say(chat, "Joining tea. PLEASE WAIT")
    until(lambda: any("Joining tea." in text for text in asked[-1]), 60, "it is at work")
    say(chat, "And beside it? PLEASE ANSWER")
    until(lambda: ("agent", "Heard: And beside it? PLEASE ANSWER") in seen(chat), 150, "it answers what joined its work")
    idle(chat, 150)
    must([text for who, text in seen(chat)[base + 2:]] == ["Joining tea. PLEASE WAIT", "And beside it? PLEASE ANSWER", "Heard: And beside it? PLEASE ANSWER"], f"words that join a running Turn are answered: {seen(chat)[base + 2:]}")
    before = len(seen(chat))
    say(chat, "Slow tea. PLEASE SLOW")
    until(lambda: ("agent", "Heard: Slow tea. PLEASE SLOW") in seen(chat), 120, "it has answered and writes on")
    time.sleep(4)
    say(chat, "While you write? PLEASE ANSWER")
    until(lambda: ("agent", "Heard: While you write? PLEASE ANSWER") in seen(chat), 120, "it answers what came while it wrote")
    idle(chat, 150)
    must(sorted(text for _, text in seen(chat)[before:]) == sorted(["Slow tea. PLEASE SLOW", "Heard: Slow tea. PLEASE SLOW", "While you write? PLEASE ANSWER", "Heard: While you write? PLEASE ANSWER"]),
         f"one word each when his words come while it writes: {seen(chat)[before:]}")
    say(chat, "Left over tea. PLEASE LATE")
    until(lambda: any("Left over tea." in text for text in asked[-1]), 60, "it is at work")
    time.sleep(3)
    api(f"sessions/{chat}/cancel", {})
    say(chat, "Quick tea. PLEASE WAIT")
    until(lambda: any("Quick tea." in text for text in asked[-1]), 90, "the next Turn runs")
    idle(chat, 150)
    must(("agent", "Too late.") not in seen(chat), f"a command left over from a stopped Turn says nothing in the next one: {seen(chat)[before + 4:]}")
    base = len(seen(chat))
    must(told("From now on you speak with `vibe send`") == 1, "the news is told once")

    giver = api("sessions", {"project_id": project, "agent_name": "giver", "model": MODEL})["id"]
    done = subprocess.run([f"{NEW}/bin/vibe", "send", chat], input="Do this. PLEASE", env={**env(NEW), "AVIBE_SESSION_ID": giver}, cwd=WORK, capture_output=True, text=True, timeout=60)
    must(done.returncode == 0, f"a letter to it: {done.stdout}{done.stderr}")
    until(lambda: rows("SELECT 1 FROM messages WHERE session_id=? AND content_text LIKE '%It is done.%'", giver), 120, "its letter back")
    idle(chat)
    beside = [(row["type"], (row["text"] or "")[:60]) for row in page(chat)[base:]]
    must(sorted(kind for kind, _ in beside if kind in ("user", "result", "notify", "interim")) == [], f"a letter and its answer stand there as letters, not as words to him: {beside}")

    say(chat, "Third tea. PLEASE WAIT")
    until(lambda: any("Third tea." in text for text in asked[-1]), 60, "it is at work")
    time.sleep(3)
    api(f"sessions/{chat}/cancel", {})
    idle(chat)
    say(chat, "Fourth tea. PLEASE ANSWER")
    until(lambda: ("agent", "Heard: Fourth tea. PLEASE ANSWER") in seen(chat), 120, "it speaks after a Stop")
    idle(chat)
    vibe(NEW, "stop")
    up(NEW, "the service, started again")
    base = len(seen(chat))
    say(chat, "Long tea. PLEASE THEN")
    until(lambda: any("Long tea." in text for text in asked[-1]), 150, "it is at work")
    time.sleep(3)
    # The service dies, so the program's own server lives on: only then is a running Turn taken up again.
    killed = subprocess.run(["pkill", "-KILL", "-f", "target/main.py|/main.py"], capture_output=True, text=True)
    print("    killed:", killed.returncode, subprocess.run(["pgrep", "-af", "opencode|main.py|vibe"], capture_output=True, text=True).stdout[:900], flush=True)
    up(NEW, "the service, started again after it died at work")
    time.sleep(60)
    idle(chat, 150)
    after = [(row["type"], (row["text"] or "")[:90]) for row in page(chat)[base:]]
    print("    a restart in the middle of its work:", after, flush=True)
    must(not any(FINAL[:30] in text or BESIDE[:20] in text for _, text in after), "no text of its own comes out over a restart")
    if BACKEND == "opencode":
        must([text for _, text in after].count("Heard after it.") == 1, "OpenCode works on over a restart, and its word comes once")
    say(chat, "Fifth tea. PLEASE ANSWER")
    until(lambda: ("agent", "Heard: Fifth tea. PLEASE ANSWER") in seen(chat), 120, "it speaks after a restart")
    idle(chat)
    must(not any(text in (FINAL, BESIDE) or text.startswith(FINAL[:30]) for _, text in seen(chat)[2:]), f"no text but the sent ones was ever shown again: {[text[:40] for _, text in seen(chat)]}")
    kept = dict(rows("SELECT type, count(*) FROM messages WHERE session_id=? AND trim(content_text)=? GROUP BY type", chat, FINAL))
    turns = rows("SELECT count(*) FROM session_turns WHERE session_id=? AND state='terminal' AND terminal_outcome='completed'", chat)[0][0]
    must(set(kept) == {"assistant", "result"} and kept["result"] == 1 and kept["assistant"] >= turns - 1, f"every final message is kept, as a step: {kept} in {turns} Turns")
    vibe(NEW, "bot", "speaking", f"+{BACKEND}", "off")
    say(chat, "Sixth tea. PLEASE ANSWER")
    until(lambda: seen(chat)[-1] == ("agent", FINAL), 120, "the old way again")
    idle(chat)
    print("    in the end:", json.dumps(seen(chat), ensure_ascii=False), flush=True)
    for words in ("First tea.", "Do this.", "Fifth tea.", "Sixth tea."):
        print(f"    above {words}", lines(words), flush=True)
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


try:
    code = main()
except SystemExit as stop:
    print(f"BAD {stop}", flush=True)
    code = 1
finally:
    subprocess.run([f"{NEW}/bin/vibe", "stop"], env=env(NEW), capture_output=True, timeout=120)
raise SystemExit(code)
