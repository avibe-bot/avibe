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
            if to == "GONE":
                return (f"(vibe agent run --agent vibey --sync --message x; echo exit $?; vibe agent run --bot main --queue --message x; echo exit $?; "
                        f"vibe agent run --agent vibey --no-reply --message x; echo exit $?) > {WORK}/gone.txt 2>&1")
            return f"vibe send {to} <<'M'\nPlease do this. JOB-{name}\nM"
        return {"final": "Given."}
    for name in reversed(re.findall(r"JOB-(\w+)", "\n".join(said))):
        if name.startswith("breaks") or name.startswith("late") and late.is_set():
            return 400  # Also when it is asked again.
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
            plan = answer(who, body["messages"])
            seen.append((who, plan))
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
    for name in ("giver", "answers", "late", "silent", "breaks", "waits", "silent2"):
        chat(project, name)
    give("answers1", chats["answers"])
    until(lambda: letters(chats["answers"]), 60, "the answer is there")
    give("late1", chats["late"], wait=False)
    give("silent1", chats["silent"])
    api(f"sessions/{chats['giver']}/messages", {"text": "GIVE-late2 TO SYNC", "metadata": {"client_message_id": "sync"}})
    until(lambda: any(name == "late2" for _, name in done if _ != chats["giver"]), 90, "a command waits for a new Session")
    waited = next(who for who, name in done if name == "late2" and who != chats["giver"])
    chats["waited"] = waited
    vibe(OLD, "stop")
    print(f"    stopped in the middle; told until here: {told(chats['silent'])}", flush=True)

    late.set()
    up(NEW, "new")
    once(chats["silent"], "given on the old version, ended without a word", "read receipt", "is idle")
    none(chats["answers"], "given and answered on the old version", 1)
    must(len(letters(chats["answers"])) == 1, "its answer stands there once")
    once(chats["late"], "cut off by the update, breaks after it", "did not complete")
    once(waited, "a command of the old version waited for it, breaks after the update", "did not complete")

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
    must(said.count("exit 2") == 3 and "vibe send main --when next" in said and "--no-reply is gone" in said, f"the gone forms, each with the command to use now:\n{said}")
    must(rows("SELECT count(*) FROM agent_runs WHERE coalesce(message,prompt)='x'") == [(0,)], "and nothing of them was started")

    vibe(NEW, "stop")
    up(NEW, "new, started again")
    time.sleep(60)
    api(f"sessions/{chats['giver']}/messages", {"text": "Anything new?", "metadata": {"client_message_id": "again"}})
    until(lambda: any("Anything new?" in text for text in heard[chats["giver"]]) and quiet(chats["giver"]), 90, "the giver looks again")
    after = {name: told(who) for name, who in chats.items() if name != "giver"}
    must(before == after, "after a restart nothing is told a second time")
    vibe(NEW, "stop")
    up(OLD, "way back")
    time.sleep(60)
    api(f"sessions/{chats['giver']}/messages", {"text": "And on the old one?", "metadata": {"client_message_id": "back"}})
    until(lambda: any("And on the old one?" in text for text in heard[chats["giver"]]) and quiet(chats["giver"]), 90, "the giver looks once more")
    must({name: told(who) for name, who in chats.items() if name != "giver"} == after, "back on the old version nothing is told a second time")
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
