"""Work given to other Sessions, over an update and way back: whoever gave it hears of each piece once, and rightly.

    python over35.py OLD_VENV NEW_VENV WORKDIR

The new version comes by its own `vibe restart`, as the button does it: its supervisor stops the old service while the new
process has already loaded and is parked (#6118). The way back is a stop and a start.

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
from datetime import datetime, timedelta, timezone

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
            if to == "SLEEP":
                return "sleep 400"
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
            # It is at work when the service gives way. Its command goes on as a Watch of its Session, which is idle only once that has ended.
            return "sleep 150; echo BAKED" if name.startswith("runson") else "sleep 400"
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
            return "sleep 400"
        if name.startswith("taskw"):
            return "sleep 6"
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
    made = api("sessions", {"agent_backend": "vibey", "agent_name": "vibey", "project_id": project, "model": MODEL})["id"]
    api(f"sessions/{made}", {"model": MODEL}, "PATCH")
    must(rows("SELECT agent_name FROM agent_sessions WHERE id=?", made)[0][0], f"{name}: an Agent stands behind the chat, as on the page")
    chats[name] = made
    return made


windows = []  # When each change began, and when the new service was there.


def service():
    return json.loads((HOME / "runtime" / "status.json").read_text())["service_pid"]


def alive(pid):
    try:
        return open(f"/proc/{pid}/stat").read().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


def released():
    """How often a process that had loaded beside the old one was let go on."""
    return sum(log.read_text(errors="replace").count("Startup phase=prewarm_released") for log in sorted((HOME / "logs").glob("vibe_*.log*")) if log.suffix != ".gz")


def renew(venv, label, then=None):
    """The running version gives way to this one. `then` is done the moment the old process is gone."""
    before, was, began = released(), service(), datetime.now(timezone.utc)
    if then:
        def waits():
            while alive(was):
                time.sleep(0.005)
            then()
        threading.Thread(target=waits, daemon=True).start()
    said = subprocess.run([f"{venv}/bin/vibe", "restart"], env=env(venv), cwd=WORK, capture_output=True, text=True, timeout=120)
    job = re.search(r"Job ID: (\S+)", said.stdout)
    if said.returncode or not job:
        raise SystemExit(f"vibe restart: {said.returncode} {said.stdout[-800:]} {said.stderr[-800:]}")

    def ended():
        at = json.loads((HOME / "runtime" / "restart_status.json").read_text())
        return at if at.get("job_id") == job[1] and isinstance(at.get("ok"), bool) else None
    at = until(ended, 300, f"{label}: the restart has ended")
    must(at["ok"] is True and at["state"] == "succeeded" and at["new_pid"] == service() != was and not alive(was), f"{label}: restarted: {at['state']} {at.get('error')} {was} -> {at['new_pid']}")
    version = until(lambda: api("version")["current"], 120, f"{label} answers")
    until(lambda: "vibey" in {each["backend"] for each in api("agents")["agents"]}, 60, "the backend is there")
    windows.append((began, datetime.now(timezone.utc)))
    print(f"== {label}: runs {version}; {at.get('stage_durations')}", flush=True)
    must(released() == before + 1, f"{label}: its process had loaded beside the old one, and was the one to go on ({released() - before})")
    running = [line for line in subprocess.run(["ps", "-eo", "pid,ppid,args"], capture_output=True, text=True).stdout.splitlines() if "service_main.py" in line]
    must(len(running) == 1 and str(service()) in running[0].split()[:1], f"{label}: one service and no process left over: {running}")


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


AGENT_TASKS = [f"task{'qw'[n % 2]}{n}" for n in range(10)]  # q answers at once, w works for six seconds.
LATER_TASKS = [f"task{'qw'[n % 2]}{n}" for n in range(20, 26)]  # The same across a later start of the new version.
BACK_TASKS = [f"task{'qw'[n % 2]}{n}" for n in range(30, 36)]  # And made and partly run by the old one, before the new one comes once more.
EVERY_TASK = [*AGENT_TASKS, *LATER_TASKS, *BACK_TASKS]
PLANNED = {}  # Every Task by name: its id, when it is due, and whose it is.


def plan(name, due, *how, who=None, venv=OLD):
    done_ = subprocess.run([f"{venv}/bin/vibe", "task", "add", "--name", name, "--at", due.isoformat(), *how], env={**env(venv), **({"AVIBE_SESSION_ID": who} if who else {})},
                           cwd=WORK, capture_output=True, text=True, timeout=60)
    if done_.returncode:
        raise SystemExit(f"task add {name}: {done_.stdout}{done_.stderr}")
    answer_ = json.loads(done_.stdout)
    PLANNED[name] = ((answer_.get("definition") or answer_.get("task") or answer_)["id"], due)


def runs_of(name):
    return rows("SELECT id, status, created_at, started_at, completed_at, substr(coalesce(error,''),1,160) FROM agent_runs WHERE definition_id=? ORDER BY created_at", PLANNED[name][0])


def ran_out(name):
    found = runs_of(name)
    return found and all(row[1] not in ("queued", "running") for row in found)


def tasks(when):
    print(f"    Tasks {when}:", flush=True)
    state = {}
    for name, (_, due) in PLANNED.items():
        found = runs_of(name)
        lines = (WORK / name).read_text().split() if name.startswith("cmd") and (WORK / name).exists() else None
        state[name] = [row[1] for row in found]
        print(f"      {name} due {due:%H:%M:%S}: {[(row[1], row[2][11:23], (row[3] or '')[11:23], (row[4] or '')[11:23], row[5]) for row in found]}{'' if lines is None else f' wrote {lines}'}", flush=True)
    return state


def cut_off(name, error):
    """A command that was at work when the old service let go: it began just before, and its Run says so."""
    due = PLANNED[name][1]
    return "interrupted" in error and any(began - timedelta(seconds=6) <= due <= there for began, there in windows)


def all_once(when):
    """Each Task has one Run, which went well, was heard once, and nobody was told of a failure."""
    now = tasks(when)
    for name in PLANNED:
        where = "ses_main" if name == "taskqpartner" else chats.get(name)
        times = sum(f"JOB-{name}" in line and "echo" not in line for text in heard.get(where, []) for line in text.splitlines()) if where else (WORK / name).read_text().split().count("ran") if (WORK / name).exists() else 0
        # A command that was at work when Avibe stopped is cut off: its Run says so, and it is never begun a second time.
        cut = name.startswith("cmd") and now[name] == ["failed"] and cut_off(name, runs_of(name)[0][5] or "")
        must((cut or now[name] == ["succeeded"]) and times == 1, f"g: {when}: {name}: Runs {now[name]}{', cut off' if cut else ''}, heard {times} time(s)")
    notices = rows("SELECT session_id, author, type, created_at, substr(content_text,1,220) FROM messages WHERE type='notify' OR (author='harness' AND content_text LIKE '%did not%' AND content_text LIKE '%ask%')")
    print("    notices:", notices, flush=True)
    ours = {*(chats[name] for name in EVERY_TASK), "ses_main", chats["called"]}
    must(not any(row[0] in ours or any(name in (row[4] or "") for name in PLANNED) for row in notices), f"g: {when}: nobody is told that a Task failed")
    late_ = [line[:200] for name in EVERY_TASK for text in heard.get(chats[name], []) for line in text.splitlines() if "late" in line]
    print("    lines that say late:", late_, flush=True)
    print("    what the maker of the commands was told:", rows("SELECT created_at, author, type, substr(content_text,1,300) FROM messages WHERE session_id=? AND author='harness' AND content_text NOT LIKE '%JOB-%'", chats["called"]), flush=True)
    print("    Runs that say it:", rows("SELECT run_type, status, source_kind, substr(coalesce(message,prompt),1,260) FROM agent_runs WHERE parent_run_id IN (SELECT id FROM agent_runs WHERE definition_id IN (SELECT value FROM json_each(?)))",
                                       json.dumps([each[0] for each in PLANNED.values()])), flush=True)


def across(venv, coming, label, names, first):
    """Tasks that fall due one after the other while this version gives way to the one that comes."""
    begin = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=30)
    for n, name in enumerate(names):
        plan(name, begin + timedelta(seconds=1.5 * n), "--session-id", chats[name], "--message", f"JOB-{name}", venv=venv)
    for n in range(3):
        plan(f"cmd{first + n}", begin + timedelta(seconds=3 * n), "--shell", f"echo ran >> {WORK}/cmd{first + n}; sleep 2; echo ended >> {WORK}/cmd{first + n}", who=chats["called"], venv=venv)
    time.sleep(max(0, (begin + timedelta(seconds=1.7) - datetime.now(timezone.utc)).total_seconds()))
    renew(coming, label)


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
    for name in ("giver", "answers", "late", "silent", "breaks", "waits", "silent2", "slow", "busy", "called", "line", "box", *EVERY_TASK):
        chat(project, name)
    give("answers1", chats["answers"])
    until(lambda: letters(chats["answers"]), 60, "the answer is there")
    give("late1", chats["late"], wait=False)
    give("silent1", chats["silent"])
    give("slow1", chats["slow"], wait=False)  # d: sent before, answered after.
    until(lambda: (chats["slow"], "slow1") in done and quiet(chats["giver"]), 60, "it is at work")
    # a: a new Session, brought in on the old version, that ends on the new one.
    api(f"sessions/{chats['giver']}/messages", {"text": "GIVE-runson1 TO NEWRUN", "metadata": {"client_message_id": "a"}})
    until(lambda: any(name == "runson1" for _, name in done if _ != chats["giver"]) and quiet(chats["giver"]), 90, "a new Session is at work")
    chats["runson"] = next(who for who, name in done if name == "runson1" and who != chats["giver"])
    # c: nobody can wait for an answer in a command any more. What waits now: a script's Run, a letter for after this Turn, one for later.
    refused = subprocess.run([f"{OLD}/bin/vibe", "agent", "run", "--agent", "vibey", "--sync", "--message", "x"], env=env(OLD), cwd=WORK, capture_output=True, text=True, timeout=60)
    must(refused.returncode == 2 and "--sync is gone" in refused.stderr, f"c: --sync is refused on the old version too: {refused.stderr.strip()}")
    script = json.loads(subprocess.run([f"{OLD}/bin/vibe", "agent", "run", "--agent", "vibey", "--model", MODEL, "--message", "JOB-runson2"],
                                       env=env(OLD), cwd=WORK, capture_output=True, text=True, timeout=60).stdout)["run"]
    until(lambda: any(name == "runson2" for _, name in done), 90, "the script's Session is at work")
    api(f"sessions/{chats['line']}/messages", {"text": "JOB-runsonline", "metadata": {"client_message_id": "line"}})
    until(lambda: (chats["line"], "runsonline") in done, 60, "it is at work")
    api(f"sessions/{chats['giver']}/messages", {"text": f"GIVE-answers3 TO NEXT:{chats['line']}", "metadata": {"client_message_id": "next"}})
    until(lambda: (chats["giver"], "answers3") in done and quiet(chats["giver"]), 60, "a letter waits for the end of its Turn")
    kept = subprocess.run([f"{OLD}/bin/vibe", "send", chats["box"], "--when", "later"], input="KEPT-letter", env={**env(OLD), "AVIBE_SESSION_ID": chats["giver"]},
                          cwd=WORK, capture_output=True, text=True, timeout=60)
    must(kept.returncode == 0, f"c: a letter for later: {(kept.stdout + kept.stderr).strip()}")
    # b: ended on the old version while who gave it is busy, so nobody has been told yet when the service stops.
    api(f"sessions/{chats['giver']}/messages", {"text": "GIVE-quick1 TO NEWRUN\nGIVE-hold TO SLEEP", "metadata": {"client_message_id": "quick"}})
    until(lambda: any(name == "quick1" for _, name in done if _ != chats["giver"]) and (chats["giver"], "hold") in done, 90, "it has ended, and the giver is busy")
    chats["quick"] = next(who for who, name in done if name == "quick1" and who != chats["giver"])
    # f, over the update: a Watch of the partner made on the old version, whose own command writes to it on the new one.
    for name, address in (("oldhandle", "main"), ("oldid", "ses_main")):
        made = subprocess.run([f"{OLD}/bin/vibe", "watch", "add", "--name", name, "--shell", f"until [ -e {WORK}/go ]; do sleep 1; done; echo 'JOB-{name}' | vibe send {address}"],
                              env={**env(OLD), "AVIBE_SESSION_ID": "ses_main"}, cwd=WORK, capture_output=True, text=True, timeout=60)
        must(made.returncode == 0, f"f: a Watch made before the update, by {address}: {made.stderr.strip()[-200:]}")
    # g: Tasks that fall due second by second while Avibe stops: some have ended, some are at work, some have just been taken, some
    # find nobody there. Late by less than five minutes, so each runs as if nothing had been, once.
    begin = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=60)
    for n, name in enumerate(AGENT_TASKS):
        plan(name, begin + timedelta(seconds=n), "--session-id", chats[name], "--message", f"JOB-{name}")
    plan("taskqpartner", begin + timedelta(seconds=4), "--session-id", "ses_main", "--message", "JOB-taskqpartner")
    for n in range(5):
        plan(f"cmd{n}", begin + timedelta(seconds=2 * n), "--shell", f"echo ran >> {WORK}/cmd{n}; sleep 2; echo ended >> {WORK}/cmd{n}", who=chats["called"])
    time.sleep(max(0, (begin + timedelta(seconds=3.4) - datetime.now(timezone.utc)).total_seconds()))
    print(f"    told until here: {told(chats['silent'])}", flush=True)
    renew(NEW, "new", late.set)
    tasks("when the new one was there")
    for name in PLANNED:
        where = "ses_main" if name == "taskqpartner" else chats.get(name)
        soon(lambda: ran_out(name) and (where is None or (where, name) in done and quiet(where)), 120, f"g: {name} has run")
    time.sleep(40)
    all_once("after the update")
    once(chats["silent"], "given on the old version, ended without a word", "read receipt", "is idle")
    none(chats["answers"], "given and answered on the old version", 1)
    must(len(letters(chats["answers"])) == 1, "its answer stands there once")
    once(chats["late"], "cut off by the update, breaks after it", "did not complete")

    soon(lambda: any("BAKED" in text for text in heard.get(chats["runson"], [])), 150, "a: its command went on over the change, and came to it", "runson")
    must(not told(chats["runson"])[1:], f"a: until then nobody calls it idle twice: {told(chats['runson'])}")
    once(chats["runson"], "a: brought in before, ended after the update with a final message", "its last reply is below", "is idle", "read receipt")
    once(chats["quick"], "b: ended before, and nobody had been told yet", "its last reply is below", "is idle", "read receipt", "callback")
    shown = json.loads(subprocess.run([f"{NEW}/bin/vibe", "runs", "show", script["id"]], env=env(NEW), cwd=WORK, capture_output=True, text=True, timeout=60).stdout)["run"]
    must(shown["status"] == "succeeded" and shown.get("result_text") == "It is all done: 42.", f"c: the script's Run goes on and ends: {shown['status']} {shown.get('result_text')!r}")
    soon(lambda: letters(chats["line"]), 100, "c: the letter for after the Turn", "line")
    time.sleep(15)
    must(len(letters(chats["line"])) == 1 and not told(chats["line"]) and sum("JOB-answers3" in line for text in heard[chats["line"]] for line in text.splitlines()) == 1,
         f"c: it waited over the update, was read once and answered once: {letters(chats['line'])} {told(chats['line'])}")
    for turn, there in (("first", 1), ("second", 0)):
        read = subprocess.run([f"{NEW}/bin/vibe", "inbox", "read"], env={**env(NEW), "AVIBE_SESSION_ID": chats["box"]}, cwd=WORK, capture_output=True, text=True, timeout=60)
        must(read.stdout.count("KEPT-letter") == there, f"c: the letter for later, the {turn} look: {' '.join((read.stdout + read.stderr).split())[:200]}")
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
    (WORK / "go").touch()
    for name in ("oldhandle", "oldid"):
        soon(lambda: ("ses_main", name) in done and quiet("ses_main"), 120, f"f: {name}, made before the update: its words wake it")
    time.sleep(20)
    until(lambda: quiet("ses_main"), 60, "the partner has ended")
    for name in ("oldhandle", "oldid"):
        lines = [line for text in heard["ses_main"] for line in text.splitlines()]
        must(sum(f"JOB-{name}" in line and "echo" not in line for line in lines) == 1, f"f: {name}, made before the update: heard once: {[line[:160] for line in lines if name in line]}")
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

    across(NEW, NEW, "new, restarted", LATER_TASKS, 20)
    time.sleep(60)
    api(f"sessions/{chats['giver']}/messages", {"text": "Anything new?", "metadata": {"client_message_id": "again"}})
    until(lambda: any("Anything new?" in text for text in heard[chats["giver"]]) and quiet(chats["giver"]), 90, "the giver looks again")
    after = {name: told(who) for name, who in chats.items() if name != "giver"}
    must(before == after, "after a restart nothing is told a second time")
    all_once("after one more start")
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
    all_once("back on the old version")
    across(OLD, NEW, "new, after the way back", BACK_TASKS, 30)
    time.sleep(75)
    all_once("on the new version after the way back")
    now = {name: told(who) for name, who in chats.items() if name != "giver"}
    now.pop("busy")
    must(now == after, "and nothing of the letters is told a second time")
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
