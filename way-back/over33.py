"""Work given to other Sessions, over an update and way back: whoever gave it hears of each piece once, and rightly.

    python over.py OLD_VENV NEW_VENV WORKDIR

The real service, engine, Turn and command line; only the model is a stand-in. An ordinary Session gives the work with `vibe send`.
On the old version: one that ends without a word, one that answers, one cut off by the update, one a command waits for (--sync).
On the new one: the same again, one that breaks, one that waits with a Task of its own, a partner that speaks by send, the gone forms.
"""
import json
import re
import subprocess
import sys
import threading
import time

import talk
from talk import HOME, MODEL, NEW, OLD, WORK, api, env, must, rows, until, up, vibe

chats, heard, done, seen = {}, {}, set(), []  # name -> id; id -> its texts of the last request; what each has done; every request
late = threading.Event()  # From here on what was cut off by the update breaks.


def one(body):
    """The Session that asks, by the id its own instructions name."""
    return re.search(r"[Ss]ession(?: id)?: `?(ses_?\w+)", body)[1]


def answer(who, messages):
    said = [text for message in messages if message["role"] == "user" for text in talk.texts(message)]
    heard[who] = said
    if who == chats.get("giver"):
        for name, to in re.findall(r"GIVE-(\w+) TO (\S+)", "\n".join(said)):
            if (who, name) in done:
                continue
            done.add((who, name))
            if to == "SYNC":
                return f"vibe agent run --agent vibey --model {MODEL} --sync --title waited --message 'Please do this. JOB-{name}'"
            if to == "NEWRUN":
                return f"vibe agent run --agent vibey --model {MODEL} --title {name} --message 'Please do this. JOB-{name}'"
            if to.startswith("NEXT:"):
                return f"vibe send {to[5:]} --when next <<'M'\nPlease do this. JOB-{name}\nM"
            if to == "GONE":
                return (f"(vibe agent run --agent vibey --sync --message x; echo exit $?; vibe agent run --bot main --sync --message x; echo exit $?; "
                        f"vibe agent run --agent vibey --wait-timeout 5 --message x; echo exit $?) > {WORK}/gone.txt 2>&1")
            return f"vibe send {to} <<'M'\nPlease do this. JOB-{name}\nM"
        return {"final": "Given."}
    for name in reversed(re.findall(r"JOB-(\w+)", "\n".join(said))):
        if name.startswith("breaks") or name.startswith("late") and late.is_set():
            return 400  # Also when it is asked again.
        if name.startswith(("runson", "slow", "holds")) and not late.is_set() or name.startswith("holds") and (who, name) not in done:
            done.add((who, name))
            return "sleep 100"  # It is at work when the service stops.
        if name.startswith(("runson", "holds")):
            done.add((who, name + " ended"))
            return {"final": "It is all done: 42."}
        if name.startswith("slow") and (who, name + " ended") not in done:
            done.add((who, name + " ended"))
            letter = re.findall(r"message from (ses\w+/\d+)", "\n".join(said))[-1]
            return f"vibe send {letter} <<'M'\nIt is done after all.\nM"
        if (who, name) in done:
            continue
        done.add((who, name))
        if name.startswith("late"):
            return "sleep 100"
        if name.startswith("answers"):
            letter = re.findall(r"message from (ses\w+/\d+)", "\n".join(said))[-1]
            return f"vibe send {letter} <<'M'\nIt is done.\nM"
        if name.startswith("waits"):
            return "vibe task add --name later --at '2027-06-01T09:00:00+00:00' --message 'Look again'"
        return {"final": "I have an opinion, and say it to nobody."}
    return {"final": "Done."}


class Listens(talk.Handler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        self.rfile = __import__("io").BytesIO(raw)
        body = json.loads(raw)
        plan = None
        if self.path.startswith("/v1/messages") and "count_tokens" not in self.path and body.get("messages") and b'"bash"' in raw:
            who = one(raw.decode())
            try:
                plan = answer(who, body["messages"])
            except Exception as error:  # A fault of this script must not look like one of the model.
                print(f"BAD the stand-in itself: {error!r}: {[text[:200] for text in heard[who]][-4:]}", flush=True)
                talk.bad.append("the stand-in")
                plan = {"final": "The stand-in broke."}
            seen.append((who, plan))
            print(f"      {time.strftime('%H:%M:%S')} {next((name for name, each in chats.items() if each == who), who)}: {str(plan)[:90]!r}", flush=True)
        if plan == 400:
            return self.send(400, json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "stand-in: this one breaks"}}).encode(), "application/json")
        with lock:
            talk.answer = lambda messages: plan
            super().do_POST()


lock = threading.Lock()


def chat(project, name):
    made = api("sessions", {"agent_backend": "vibey", "project_id": project, "model": MODEL})["id"]
    api(f"sessions/{made}", {"model": MODEL}, "PATCH")
    chats[name] = made
    return made


def quiet(who):
    state = api(f"sessions/{who}/turn-state")
    return state["foreground"] == "idle" and not state["in_flight"] and not state["pending_input_count"]


def give(name, to, wait=True):
    api(f"sessions/{chats['giver']}/messages", {"text": f"GIVE-{name} TO {to}", "metadata": {"client_message_id": name}})
    until(lambda: (chats["giver"], name) in done, 60, f"{name} is given")
    if wait:
        until(lambda: (to, name) in done and quiet(to), 90, f"{name}: the other one has ended")
        until(lambda: quiet(chats["giver"]), 90, "the giver has ended")


def record(*names):
    """What stands about these Sessions, for a red."""
    for name in names:
        who = chats.get(name)
        if not who:
            continue
        print(f"  == {name} {who}", flush=True)
        for sql in ("SELECT 'turn', id, state, terminal_outcome, settled_by, created_at, terminal_at, substr(terminal_evidence_json, 1, 500) FROM session_turns WHERE session_id=? ORDER BY created_at",
                    "SELECT 'run', id, status, source_kind, source_actor, callback_session_id, callback_status, created_at, completed_at, substr(error, 1, 300), substr(metadata_json, 1, 900) FROM agent_runs WHERE session_id=? ORDER BY created_at",
                    "SELECT 'input', id, state, turn_id, submitted_at, priority, substr(delivery_history_json, 1, 900) FROM message_deliveries WHERE session_id=? ORDER BY submitted_at",
                    "SELECT 'message', context_seq, created_at, author, type, source, substr(coalesce(content_text, content_json), 1, 260) FROM messages WHERE session_id=? ORDER BY created_at, rowid"):
            try:
                for row in rows(sql, who):
                    print("   ", *row, flush=True)
            except Exception as error:
                print("    not read:", error, flush=True)
        for log in sorted((HOME / "logs").glob("vibe_remote.log*")):
            for line in log.read_text(errors="replace").splitlines():
                if who in line and "web push" not in line:
                    print("    log", line[:420], flush=True)


def soon(test, seconds, what, *names):
    """Like until, but a red here does not end the walk."""
    try:
        until(test, seconds, what)
    except SystemExit as stop:
        must(False, f"{what}: not within {seconds} s")
        record(*names)
        return False
    return True


def told(who):
    """Every line about this Session, or about the letter to it, that the giver has read, but for its own letters."""
    numbers = [str(row[0]) for row in rows("SELECT number FROM agent_messages WHERE sender_session_id=? AND receiver_session_id=?", chats["giver"], who)]
    return [line for text in heard.get(chats["giver"], []) for line in text.splitlines() if line.startswith("[Harness: ") and " message from " not in f" {line[10:]}"
            and (who in line or any(re.search(rf"\byour (?:message )?{number}\b", line) for number in numbers))]


def letters(who):
    return [line for text in heard.get(chats["giver"], []) for line in text.splitlines() if line.startswith(f"[Harness: message from {who}/")]


def once(who, what, *words):
    """Exactly one line, with one of these words; looked at again after the supervisor has had time for a second one."""
    until(lambda: told(who), 100, f"{what}: a line")
    time.sleep(45)
    lines = told(who)
    must(len(lines) == 1 and any(word in lines[0] for word in words), f"{what}: told once: {lines}")


def none(who, what, seconds=45):
    time.sleep(seconds)
    must(not told(who), f"{what}: nothing is told: {told(who)}")


def main():
    for folder in (WORK / "home", HOME, WORK / "project"):
        folder.mkdir(parents=True)
    threading.Thread(target=talk.ThreadingHTTPServer(("127.0.0.1", talk.PORT), Listens).serve_forever, daemon=True).start()
    subprocess.run([f"{OLD}/bin/python", "-c", talk.SEED], env=env(OLD), cwd=WORK, check=True, timeout=60)
    up(OLD, "old")
    until(lambda: talk.model_source() or True, 240, "the stand-in is a source")
    api("sessions/main")
    api("sessions/ses_main", {"model": MODEL}, "PATCH")
    api("settings/experimental/topic-list", {"enabled": True}, "PUT")
    project = api("projects", {"folder_path": str(WORK / "project")})
    project = project.get("project", project)["id"]
    for name in ("giver", "answers", "late", "silent", "breaks", "waits", "silent2", "slow", "busy", "called"):
        chat(project, name)
    give("answers1", chats["answers"])
    until(lambda: letters(chats["answers"]), 60, "the answer is there")
    give("late1", chats["late"], wait=False)
    give("silent1", chats["silent"])
    give("slow1", chats["slow"], wait=False)  # d: sent before, answered after.
    until(lambda: (chats["slow"], "slow1") in done and quiet(chats["giver"]), 60, "it is at work")
    # a: a new Session, brought in on the old version, that ends on the new one. c: a script of nobody's waits with --sync.
    api(f"sessions/{chats['giver']}/messages", {"text": "GIVE-runson1 TO NEWRUN", "metadata": {"client_message_id": "a"}})
    until(lambda: any(name == "runson1" for _, name in done if _ != chats["giver"]) and quiet(chats["giver"]), 90, "a new Session is at work")
    chats["runson"] = next(who for who, name in done if name == "runson1" and who != chats["giver"])
    script = subprocess.Popen([f"{OLD}/bin/vibe", "agent", "run", "--agent", "vibey", "--model", MODEL, "--sync", "--message", "JOB-runson2"],
                              env=env(OLD), cwd=WORK, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    until(lambda: any(name == "runson2" for _, name in done), 90, "the script's Session is at work")
    # b: ended on the old version while who gave it is busy, so nobody has been told yet when the service stops.
    api(f"sessions/{chats['giver']}/messages", {"text": "GIVE-quick1 TO NEWRUN\nGIVE-late2 TO SYNC", "metadata": {"client_message_id": "sync"}})
    until(lambda: any(name == "quick1" for _, name in done if _ != chats["giver"]), 90, "it has ended")
    chats["quick"] = next(who for who, name in done if name == "quick1" and who != chats["giver"])
    until(lambda: any(name == "late2" for _, name in done if _ != chats["giver"]), 90, "a command waits for a new Session")
    waited = next(who for who, name in done if name == "late2" and who != chats["giver"])
    chats["waited"] = waited
    vibe(OLD, "stop")
    print(f"    stopped in the middle; told until here: {told(chats['silent'])}", flush=True)

    late.set()
    until(lambda: script.poll() is not None or True, 1, "")
    up(NEW, "new")
    if sys.argv[4:] == ["rc32"]:  # The same act on the published version alone: only stopped and started.
        soon(lambda: letters(chats["slow"]), 120, "d on rc32 alone: its answer")
        time.sleep(20)
        print("    letters:", letters(chats["slow"]), "told:", told(chats["slow"]), flush=True)
        record("slow", "late", "runson")
        return 1 if talk.bad else 0
    once(chats["silent"], "given on the old version, ended without a word", "read receipt", "is idle")
    none(chats["answers"], "given and answered on the old version", 1)
    must(len(letters(chats["answers"])) == 1, "its answer stands there once")
    once(chats["late"], "cut off by the update, breaks after it", "did not complete")
    once(waited, "a command of the old version waited for it, breaks after the update", "did not complete")

    once(chats["runson"], "a: brought in before, ended after the update with a final message", "its last reply is below", "is idle", "read receipt")
    once(chats["quick"], "b: ended before, and nobody had been told yet", "its last reply is below", "is idle", "read receipt", "callback")
    try:
        said, _ = script.communicate(timeout=150)
    except subprocess.TimeoutExpired:
        script.kill()
        said = "IT STILL WAITS"
    print("    c: the script that waited, exit", script.returncode, "said:", " ".join(said.split())[-700:], flush=True)
    must("IT STILL WAITS" not in said and said.strip(), "c: the command ends and says how it went")
    soon(lambda: letters(chats["slow"]), 100, "d: its answer", "slow", "late", "runson")
    time.sleep(20)
    must(len(letters(chats["slow"])) == 1 and not told(chats["slow"]), f"d: sent before, answered once after: {letters(chats['slow'])} {told(chats['slow'])}")

    # e: the old command from a script, which reads three fields of the answer.
    for flag, who, name in (("--bot", "main", "oldbot"), ("--session-id", chats["called"], "oldsession")):
        got = subprocess.run([f"{NEW}/bin/vibe", "agent", "run", flag, who, "--message", f"It burns. JOB-{name}"], env=env(NEW), cwd=WORK, capture_output=True, text=True, timeout=60)
        answer_ = json.loads(got.stdout or "{}")
        to = "ses_main" if who == "main" else who
        must(got.returncode == 0 and answer_.get("ok") is True and answer_["run"]["id"] and answer_["run"]["session_id"] == to, f"e: {flag}: exit {got.returncode}, {got.stderr.strip()}")
        until(lambda: (to, name) in done and quiet(to), 90, f"e: {flag}: it is read")
        lines = [line for text in heard[to] for line in text.splitlines()]
        must(sum(f"JOB-{name}" in line for line in lines) == 1 and sum("sent with an old command, gone from " in line and f"vibe send {who}" in line for line in lines) == 1,
             f"e: {flag}: heard once, and its line says that the command is old")
    # f: a Watch of the partner writes to its own Session.
    for name, address in (("byhandle", "main"), ("byid", "ses_main")):
        made = subprocess.run([f"{NEW}/bin/vibe", "watch", "add", "--name", name, "--shell", f"echo 'JOB-{name}' | vibe send {address}"],
                              env={**env(NEW), "AVIBE_SESSION_ID": "ses_main"}, cwd=WORK, capture_output=True, text=True, timeout=60)
        must(made.returncode == 0, f"f: a Watch by {address}: {made.stderr.strip()[-200:]}")
        until(lambda: ("ses_main", name) in done and quiet("ses_main"), 90, f"f: {address}: its words wake it")
        time.sleep(15)
        until(lambda: quiet("ses_main"), 60, "the partner has ended")
        lines = [line for text in heard["ses_main"] for line in text.splitlines()]
        must(sum(f"JOB-{name}" in line and "echo" not in line for line in lines) == 1, f"f: by {address}: heard once: {[line[:160] for line in lines if name in line]}")

    give("silent3", chats["silent2"])
    until(lambda: told(chats["silent2"]), 100, "a line")
    [line] = told(chats["silent2"])
    must(re.fullmatch(rf'\[Harness: {chats["silent2"]} is idle, your \d+ "Please do this\. JOB-silent3" has no answer, \d{{4}}-\d\d-\d\d \d\d:\d\d UTC\S*\]', line),
         f"on the new version, word for word: {line}")
    must(sum(text.count("I have an opinion") for text in heard[chats["giver"]]) == sum("its last reply is below" in line for line in told(chats["silent"])), "no word of the other one stands in what the giver reads, but for a receipt of the old version")
    give("breaks1", chats["breaks"], wait=False)
    once(chats["breaks"], "one that breaks", "did not complete")
    give("answers2", chats["answers"])
    none(chats["answers"], "answered on the new version")
    must(len(letters(chats["answers"])) == 2, "its second answer stands there")
    give("waits1", chats["waits"])
    none(chats["waits"], "it waits with a Task it made for this", 60)
    [task] = rows("SELECT id FROM run_definitions WHERE session_id=? AND deleted_at IS NULL", chats["waits"])
    vibe(NEW, "task", "remove", task[0])
    once(chats["waits"], "the Task is gone", "is idle")
    give("silentpartner", "main", wait=False)
    until(lambda: ("ses_main", "silentpartner") in done and quiet("ses_main"), 90, "the partner has ended")
    must(rows("SELECT json_extract(terminal_evidence_json,'$.speaks_by_send') FROM session_turns WHERE session_id='ses_main' ORDER BY created_at DESC LIMIT 1") == [(1,)],
         "the partner speaks by send")
    until(lambda: any(" main is idle, your " in f" {line[10:]}" for line in told("main is idle")), 100, "the partner is named")
    time.sleep(45)
    must(len(told("main is idle")) == 1, f"a partner that ends without a word is told of once: {told('main is idle')}")
    before = {name: told(who) for name, who in chats.items() if name != "giver"}

    api(f"sessions/{chats['giver']}/messages", {"text": "GIVE-gone TO GONE", "metadata": {"client_message_id": "gone"}})
    until(lambda: (chats["giver"], "gone") in done and quiet(chats["giver"]), 90, "the gone forms are tried")
    said = until(lambda: (WORK / "gone.txt").exists() and (WORK / "gone.txt").read_text(), 30, "their answers")
    must(said.count("exit 2") == 3 and "vibe send main" in said and "--wait-timeout is gone" in said, f"who waits for an answer is refused, with the command to use now:\n{said}")
    must(rows("SELECT count(*) FROM agent_runs WHERE coalesce(message,prompt)='x'") == [(0,)], "and nothing of them was started")

    vibe(NEW, "stop")
    up(NEW, "new, started again")
    time.sleep(60)
    api(f"sessions/{chats['giver']}/messages", {"text": "Anything new?", "metadata": {"client_message_id": "again"}})
    until(lambda: any("Anything new?" in text for text in heard[chats["giver"]]) and quiet(chats["giver"]), 90, "the giver looks again")
    after = {name: told(who) for name, who in chats.items() if name != "giver"}
    must(before == after, "after a restart nothing is told a second time")
    # d, the other way: sent on the new version to one at work, and still waiting there when it goes back.
    give("holds1", chats["busy"], wait=False)
    until(lambda: (chats["busy"], "holds1") in done and quiet(chats["giver"]), 90, "it is at work")
    api(f"sessions/{chats['giver']}/messages", {"text": f"GIVE-waiting1 TO NEXT:{chats['busy']}", "metadata": {"client_message_id": "waiting"}})
    until(lambda: (chats["giver"], "waiting1") in done and quiet(chats["giver"]), 60, "the letter waits there")
    must((chats["busy"], "waiting1") not in done and rows("SELECT count(*) FROM message_deliveries WHERE session_id=? AND state='queued'", chats["busy"]) == [(1,)], "d: it has not been read yet")
    after = {name: told(who) for name, who in chats.items() if name != "giver"}
    vibe(NEW, "stop")
    up(OLD, "way back")
    until(lambda: (chats["busy"], "waiting1") in done and quiet(chats["busy"]), 180, "d: the letter of the new version is read on the old one")
    must(sum("JOB-waiting1" in line for text in heard[chats["busy"]] for line in text.splitlines()) == 1, "d: once")
    time.sleep(60)
    api(f"sessions/{chats['giver']}/messages", {"text": "And on the old one?", "metadata": {"client_message_id": "back"}})
    until(lambda: any("And on the old one?" in text for text in heard[chats["giver"]]) and quiet(chats["giver"]), 90, "the giver looks once more")
    now = {name: told(who) for name, who in chats.items() if name != "giver"}
    print("    about the one that waited:", now.pop("busy"), after.pop("busy"), flush=True)
    must(now == after, "back on the old version nothing is told a second time")
    for text in heard[chats["giver"]]:
        for line in text.splitlines():
            if line.startswith("[Harness: "):
                print("    read:", line[:260], flush=True)
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


try:
    code = main()
except SystemExit as stop:
    print(f"BAD {stop}", flush=True)
    code = 1
finally:
    for text in heard.get(chats.get("giver"), []):
        for line in text.splitlines():
            if line.startswith("[Harness: "):
                print("    in the end:", line[:200], flush=True)
    for venv in (NEW, OLD):
        subprocess.run([f"{venv}/bin/vibe", "stop"], env=env(venv), capture_output=True, timeout=120)
raise SystemExit(code)
