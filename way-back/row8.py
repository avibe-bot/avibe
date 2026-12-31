"""Row 15 of 3.3.0, the partner side's part, on the very wheel, and all of row 8 of rc1 again: a real service, engine, Turns, command line; only the model is a
stand-in. It writes its answer into its last message, and again after it was told that nobody reads that (#7117, #7128). And a wait
for his answer is asked about once (#7059). An answer written as a command that nobody ran is shown as what it says (#7164).

    python row8.py OLD_VENV NEW_VENV WORKDIR
"""
import json
import re
import sqlite3
import subprocess
import threading
import time

import talk
from talk import HOME, MODEL, NEW, OLD, WORK, api, env, must, page, rows, until, up, vibe

LINE = "The user has been told nothing since their last message"
FORGOT = "the user has written there since, and you still wait for the answer"
seen, hung, results, lock, let_go = [], [], [], threading.Lock(), threading.Event()


def asked_for(text, key):
    found = re.findall(rf"^{key}: (.+)$", text, re.M)
    return found[-1].replace("\\n", "\n") if found else None


def answer(messages):
    """RUN: a command, once. SAYS: its last message. AFTER: what it writes behind the line; HANG: it never comes to that."""
    users = [index for index, each in enumerate(messages) if each["role"] == "user" and talk.texts(each)]
    said = "\n".join(talk.texts(messages[users[-1]]))
    ran = json.dumps(messages[users[-1] + 1:], ensure_ascii=False)
    if "tool_result" in ran:
        results.append(ran)
    seen.append(said)
    if LINE in said:
        before = next(text for index in reversed(users[:-1]) if asked_for(text := "\n".join(talk.texts(messages[index])), "SAYS"))
        after = asked_for(before, "AFTER") or "I said so."
        if after.startswith("SEND "):
            where = re.search(r"Say it with (vibe send \S+);", said)[1]
            return {"final": "Sent."} if "tool_result" in ran else f"{where} <<'M'\n{after[5:]}\nM"
        if after == "HANG":  # The first time alone: asked again behind a restart, a model answers.
            first = before not in hung
            hung.append(before)
            return {"hang": True} if first else {"final": "I said so."}
        return {"final": "" if after == "NOTHING" else after}
    if (command := asked_for(said, "RUN")) and "tool_result" not in ran:
        return command
    return {"final": asked_for(said, "SAYS") or "{}"}


class Obeys(talk.Handler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body, plan = json.loads(raw), None
        if self.path.startswith("/v1/messages") and "count_tokens" not in self.path and body.get("messages") and b'"bash"' in raw:
            with lock:
                try:
                    plan = answer(body["messages"])
                except Exception as error:
                    print(f"BAD the stand-in itself: {error!r}", flush=True)
                    talk.bad.append("the stand-in")
                    plan = {"final": "{}"}
            print(f"      {time.strftime('%H:%M:%S')} {str(plan)[:140]}", flush=True)
            if isinstance(plan, dict) and plan.get("hang"):
                let_go.wait(300)
                plan = {"final": ""}
        self.rfile = __import__("io").BytesIO(raw)
        with lock:
            talk.answer = lambda messages: plan
            super().do_POST()


def quiet():
    state = api("sessions/ses_main/turn-state")
    return state["foreground"] == "idle" and not state["in_flight"] and not state["pending_input_count"]


def rest():
    until(quiet, 120, "the partner is idle")
    time.sleep(2)
    until(quiet, 120, "the partner is idle")


def ask(chat, *lines, wait=True, **more):
    words = "\n".join(lines)
    api(f"sessions/{chat}/messages", {"text": words, **more, "metadata": {"client_message_id": talk.secrets.token_hex(8)}})
    until(lambda: any(lines[0] in said for said in seen), 90, f"it reads {lines[0]!r}")
    if wait:
        rest()


def shown(chat):
    return [row["text"] for row in page(chat) if row["author"] == "agent" and row["type"] == "result"]


def lines():
    return sum(1 for said in seen if LINE in said)


def words_of_a_word(chat, words):
    """The brought-out word: it has a number, and answers his message."""
    there = page(chat)
    row, his = next(row for row in there if row["author"] == "agent" and row["text"] == words), [row for row in there if row["author"] == "user"][-1]
    return bool(row.get("number")) and (row.get("quote") or {}).get("message_id") == his["id"]


def written(to, words):
    return f"vibe send {to} <<'M'\\n{words}\\nM"


def lost_twice(chat, name, words, *, others=()):
    """He asks here; the answer stands here, once, and nowhere else."""
    before, rest_of, told = shown(chat), {each: shown(each) for each in others}, lines()
    ask(chat, f"Question {name}?", f"SAYS: {words}", "AFTER: I have sent it.")
    must(shown(chat) == [*before, words] and lines() == told + 1, f"{name}: he reads the words, once, after one line: {shown(chat)[len(before):]}")
    must(words_of_a_word(chat, words), f"{name}: with its number, as the answer to his message")
    must(all(shown(each) == was for each, was in rest_of.items()), f"{name}: and in no other room")


PROBE = """
from datetime import datetime, timezone
import json
from sqlalchemy import text
from storage import matters, turn_speech
from storage.db import create_sqlite_engine
from storage.message_deliveries import admitted_authority
now = datetime.now(timezone.utc)
with create_sqlite_engine().connect() as conn:
    print('slip', turn_speech.slip_enabled(conn), 'now', now)
    waits = conn.execute(text(matters.WAITS_FOR_HIM)).mappings().all()
    print('waits for him', [dict(w) for w in waits], 'all', conn.execute(text('SELECT * FROM session_waits')).mappings().all())
    for w in waits:
        said = conn.execute(text('SELECT m.id, m.session_id, m.created_at FROM agent_messages a JOIN messages m ON m.id=a.room_message_id WHERE a.number=:n'), {'n': w['on_number']}).all()
        print('question', said)
        for r in conn.execute(text(matters.ROWS_OF_A_ROOM), {'room': said[0][1], 'at': said[0][2], 'last': '~', 'heard': matters.TOPIC_INPUT}).mappings():
            who = matters._json(admitted_authority(dict(r))) if r['metadata_json'] is not None else 'not looked at'
            print('row', r['id'], r['created_at'], r['heard_at'], 'later', r['heard_at'] > w['written_at'], 'whose', who, 'same', matters._same_person(w['authority_json'], who) if r['metadata_json'] is not None else None, (r['metadata_json'] or '')[:300])
        print('his words', [x and x['id'] for x in matters._his_words(conn, w, since=w['written_at'])])
    print('due', matters.he_wrote_since(conn, now))
    print('news', conn.execute(text('SELECT * FROM matter_news')).all(), conn.execute(text("SELECT * FROM runtime_records WHERE record_type='wait_asked'")).all())
    print('runs', conn.execute(text("SELECT id, status, source_kind, source_actor, session_id, substr(error,1,200) FROM agent_runs ORDER BY created_at DESC LIMIT 4")).all())
"""


def main():
    for folder in (WORK / "home", HOME, WORK / "project"):
        folder.mkdir(parents=True)
    threading.Thread(target=talk.ThreadingHTTPServer(("127.0.0.1", talk.PORT), Obeys).serve_forever, daemon=True).start()
    subprocess.run([f"{OLD}/bin/python", "-c", talk.SEED], env=env(OLD), cwd=WORK, check=True, timeout=60)
    up(OLD, "3.3.0rc1")
    until(lambda: talk.model_source() or True, 240, "the stand-in is a source")
    api("sessions/main")
    api("sessions/ses_main", {"model": MODEL}, "PATCH")
    ask("ses_main", "Question before the update?", f"SAYS: {written('main', 'It is 40.')}", "AFTER: I have sent it.")
    must(shown("ses_main") == [written("main", "It is 40.").replace("\\n", "\n")] and lines() == 1, f"the version before shows the command itself, so this walk can be red: {shown('ses_main')}")
    vibe(OLD, "stop")

    at_new = len(seen)
    up(NEW, "3.3.0")
    settings = {key for (key,) in rows("SELECT key FROM state_meta WHERE key LIKE 'experimental.speaks%' OR key LIKE 'experimental.closing%'")}
    must(not settings, f"no switch of ours is set: a partner as everybody gets it {sorted(settings)}")
    project = api("projects", {"folder_path": str(WORK / "project")})
    project = project.get("project", project)["id"]
    topic, inside = (api("sessions", {"partner": "main", "project_id": where})["id"] for where in (None, project))

    lost_twice("ses_main", "main chat", "It is 41.", others=(topic, inside))
    lost_twice(topic, "topic", "It is 42.", others=("ses_main", inside))
    lost_twice(inside, "topic in a Project", "It is 43.", others=("ses_main", topic))

    # Looking back up to a number says that something newer stands behind it (#7199).
    first = next(row["number"] for row in page(topic) if row["author"] == "user")
    ask(topic, "Look back.", f"RUN: vibe topic read {topic}/{first}", "SAYS: {}", "AFTER: NOTHING")
    must(f"2 newer: vibe topic read {topic}" in results[-1] and ", you" not in results[-1], f"up to a number it says what stands behind: {results[-1][-160:]}")

    # The answer stands in a command that it wrote as its text.
    for room, name, others in (("ses_main", "main chat", (topic, inside)), (topic, "topic", ("ses_main", inside)), (inside, "topic in a Project", ("ses_main", topic))):
        was, told, beside = shown(room), lines(), {each: shown(each) for each in others}
        said = written("main/3" if room == "ses_main" else room, f"In its command, {name}.\\n---\\n[Yes] | [No]")
        ask(room, f"Question command {name}?", f"SAYS: {said}", f"AFTER: {said}")
        must(shown(room) == [*was, f"In its command, {name}."] and lines() == told + 1, f"{name}, written as a command: he reads what it says, once: {shown(room)[len(was):]}")
        must(words_of_a_word(room, f"In its command, {name}.") and next(row for row in page(room) if row["text"] == f"In its command, {name}.")["content"].get("quick_replies") == ["Yes", "No"],
             f"{name}: with its number, its buttons, as the answer to his message")
        must(all(shown(each) == rows_ for each, rows_ in beside.items()), f"{name}: and in no other room")
    was = shown("ses_main")
    said = written(topic, "Meant for the topic.")
    ask("ses_main", "Question elsewhere?", f"SAYS: {said}", "AFTER: I did.")
    must(shown("ses_main") == [*was, said.replace("\\n", "\n")], f"sent to another room it stays whole where he asked: {shown('ses_main')[len(was):]}")
    was = shown(topic)
    ask(topic, "Question empty?", f"SAYS: {written(topic, ' ')}", f"AFTER: {written(topic, ' ')}")
    must(shown(topic) == was, "a command that says nothing shows nothing")

    was = shown(topic)
    ask(topic, "Question silence?", "SAYS: Nothing to add.", "AFTER: NOTHING")
    must(shown(topic) == was, "an end without words behind the line stays silence")
    ask(topic, "Question sent?", "SAYS: It is 44.", "AFTER: SEND It is 44, sent.")
    must(shown(topic) == [*was, "It is 44, sent."], f"what it sends after the line stands there alone: {shown(topic)[len(was):]}")
    told = lines()
    ask(topic, "Question told?", "RUN: vibe send " + topic + " <<< 'Told by command.'", "SAYS: I told him.")
    must(shown(topic) == [*was, "It is 44, sent.", "Told by command."] and lines() == told, "who was told by command hears nothing twice, and no line comes")

    # One last message for two rooms: he asks in the topic, and beside it in the main chat, which more people read.
    in_topic, in_main = shown(topic), shown("ses_main")
    turns = rows("SELECT count(*) FROM session_turns WHERE session_id='ses_main'")[0][0]
    ask(topic, "Question private: what do we pay Zebrafink?", "RUN: sleep 15", "SAYS: 9,000 a month.", wait=False)
    ask("ses_main", "Question open: is it noon?", "SAYS: Zebrafink gets 9,000 a month. And it is noon.", "AFTER: I said both.")
    joined = rows("SELECT count(*) FROM session_turns WHERE session_id='ses_main'")[0][0] - turns
    must(joined == 1, f"both were heard in one Turn ({joined})")
    must(shown(topic) == [*in_topic, "Zebrafink gets 9,000 a month. And it is noon."] and shown("ses_main") == in_main, "the answer to both stands in the topic, not in the main chat")

    # The process dies while the model is at the line.
    was, told = shown(topic), lines()
    ask(topic, "Question death?", "SAYS: It is 45.", "AFTER: HANG", wait=False)
    until(lambda: lines() == told + 1, 60, "the line is before the model")
    must(shown(topic) == was, "until then nothing is shown")
    subprocess.run(["pkill", "-KILL", "-f", "main.py"])
    time.sleep(3)
    let_go.set()
    requests = lines()
    up(NEW, "again, after it died")
    until(lambda: shown(topic) != was, 120, "the words are shown")
    rest()
    must(shown(topic) == [*was, "It is 45."] and lines() == requests and sum("Question death?" in said for said in seen) == 1, f"over a process that died he reads them, once, and no model is asked again: {shown(topic)[len(was):]}")

    # The same with the restart a person asks for (#7101): it lets work finish, and this one does not.
    let_go.clear()
    was, told = shown(topic), lines()
    ask(topic, "Question restart?", "SAYS: It is 50.", "AFTER: HANG", wait=False)
    until(lambda: lines() == told + 1, 60, "the line is before the model")
    def service():
        return set(subprocess.run(["pgrep", "-f", "main.py"], capture_output=True, text=True).stdout.split())

    begun, before = time.monotonic(), service()
    vibe(NEW, "restart")
    until(lambda: (now := service()) and not now & before and api("version")["current"], 120, "another process answers after the restart")
    print(f"      the restart took {time.monotonic() - begun:.0f} s", flush=True)
    until(lambda: shown(topic) != was, 150, "the words are shown after a restart")
    let_go.set()
    rest()
    must(shown(topic) == [*was, "It is 50."], f"over a restart by command he reads them, once: {shown(topic)[len(was):]}, the line {lines() - told} times")

    # An ordinary chat speaks like a partner since 3.3.0: what it only wrote is brought back by the line, once.
    chat = api("sessions", {"agent_backend": "vibey", "agent_name": "vibey", "project_id": project, "model": MODEL})["id"]
    api(f"sessions/{chat}", {"model": MODEL}, "PATCH")
    told = lines()
    api(f"sessions/{chat}/messages", {"text": "Question ordinary?\nSAYS: It is 46.", "metadata": {"client_message_id": "ordinary"}})
    until(lambda: shown(chat) == ["It is 46."], 90, "an ordinary chat answers")
    time.sleep(5)
    must(shown(chat) == ["It is 46."] and lines() == told + 1, f"an ordinary chat too: what it only wrote he is shown, once, after one line: {shown(chat)}, {lines() - told}")

    # Every chat speaks by command, as on the owner's machine.
    vibe(NEW, "bot", "speaking", "+every", "on")
    said, told = written(chat, "It is 49."), lines()
    api(f"sessions/{chat}/messages", {"text": f"Question ordinary, by command?\nSAYS: {said}\nAFTER: {said}", "metadata": {"client_message_id": "ordinary2"}})
    until(lambda: len(shown(chat)) > 1, 90, "an ordinary chat that speaks by command answers")
    time.sleep(5)
    must(shown(chat) == ["It is 46.", "It is 49."] and lines() == told + 1, f"an ordinary chat, written as a command: what it says, once: {shown(chat)[1:]}")

    # With the slip, as on the owner's machine.
    vibe(NEW, "bot", "speaking", "+slip", "on")
    was = shown(topic)
    ask(topic, "Question slip?", 'SAYS: It is 47.\\n{"doing": {"walk": "at it"}}', "AFTER: {\"doing\": {\"walk\": \"still\"}} I said so.")
    must(shown(topic) == [*was, "It is 47."], f"only the words, never the slip: {shown(topic)[len(was):]}")
    was = shown(topic)
    told = lines()
    ask(topic, "Question bare slip?", "SAYS: {}", "AFTER: It is 48.")
    must(shown(topic) == was and lines() == told + 1, f"where the first end had no words, silence was chosen, and what follows the line is not shown (#7213): {shown(topic)[len(was):]}, the line {lines() - told} times")

    # A small model writes the example of the prompt again (#7220).
    example = subprocess.run([f"{NEW}/bin/python", "-c", "import json; from core.speaking_texts import CLOSING_SLIP as c; t = c.format(); print(json.dumps(json.JSONDecoder(strict=False).raw_decode(t, t.index('{'))[0]))"],
                             env=talk.env(NEW), cwd=talk.WORK, capture_output=True, text=True, check=True, timeout=60).stdout.strip()
    must('"rc36"' in example, "the example is the one of the prompt")
    was = shown(topic)
    ask(topic, "Question example?", f"RUN: {written(topic, 'It is 51.')}", f"SAYS: {example}")
    named = [name for table in ("session_matters", "session_waits") for name, in rows(f"SELECT name FROM {table} WHERE name IN ('rc36', 'test machine', 'dark cards')")]
    must(shown(topic) == [*was, "It is 51."] and not named, f"the prompt's own example is nobody's matter, and nobody sees it: {shown(topic)[len(was):]} {named}")

    # A wait for his answer (#7059).
    ask("ses_main", "Ask me something.", "RUN: vibe send main <<< 'A or B?'", "SAYS: {}")
    number = next(row["number"] for row in page("ses_main") if row["text"] == "A or B?")
    ask("ses_main", "And wait for it.", "RUN: vibe send main <<< 'I wait.'", 'SAYS: {"next": {"answer": {"after": "main/%s", "message": "I let it merge"}}}' % number)
    must(rows("SELECT count(*) FROM session_waits WHERE session_id='ses_main' AND name='answer'")[0][0] == 1, "it waits for his answer")
    ask("ses_main", "The cheaper one, please.", "RUN: vibe send main <<< 'Fine.'", "SAYS: {}")
    time.sleep(15)
    must(not any(FORGOT in said for said in seen), "nobody is asked before the hour is over")
    with sqlite3.connect(f"{HOME}/state/vibe.sqlite", timeout=30) as conn:  # An hour goes by.
        for table, column, where in (("session_waits", "written_at", "session_id='ses_main' AND name='answer'"),
                                     ("messages", "delivered_at", "session_id='ses_main' AND type='user' AND delivered_at IS NOT NULL")):
            from datetime import datetime, timedelta
            for key, at in conn.execute(f"SELECT rowid, {column} FROM {table} WHERE {where}").fetchall():  # All he said: else what came before the wait looks new.
                moved = (datetime.fromisoformat(at.replace("Z", "+00:00")) - timedelta(minutes=70))
                conn.execute(f"UPDATE {table} SET {column}=? WHERE rowid=?", (moved.isoformat().replace("+00:00", "Z") if at.endswith("Z") else moved.isoformat(timespec="milliseconds"), key))
    try:
        until(lambda: any(FORGOT in said for said in seen), 100, "it is asked whether his answer has come")
    except SystemExit as late:
        done = subprocess.run([f"{NEW}/bin/python", "-c", PROBE], env=env(NEW), cwd=WORK, capture_output=True, text=True, timeout=60)
        print("PROBE", done.stdout, done.stderr[-1500:], flush=True)
        raise late
    rest()
    time.sleep(45)
    asked = [said for said in seen if FORGOT in said]
    must(len(asked) == 1 and f"main/{number}" in asked[0] and "I let it merge" not in asked[0], f"once, with the place and without its own note: {asked[:2]}")
    words = 'Has it come? Then go on, and end that wait in your closing slip: {"next": {"answer": null}}. If not, leave it.'
    must(words in asked[0], f"it shows the very thing to write (#7171): {asked[0].splitlines()[-1]}")
    ask("ses_main", "It has come.", 'SAYS: {"next": {"answer": null}}')
    must(rows("SELECT count(*) FROM session_waits WHERE session_id='ses_main' AND name='answer'")[0][0] == 0, "and that, written as it stands, ends the wait")
    must(all(said.count("end again without a word.]") == 1 for said in seen[at_new:] if LINE in said), "the line says that silence is an end without a word (#7182)")

    # The way back, with such words standing, and up again.
    stand = {each: shown(each) for each in ("ses_main", topic, inside, chat)}
    vibe(NEW, "stop")
    up(OLD, "way back")
    must({each: shown(each) for each in stand} == stand, "the version before shows the same words")
    vibe(OLD, "stop")
    up(NEW, "up again")
    must({each: shown(each) for each in stand} == stand, "and so does this one again")
    everything = [text for each in stand for text in shown(each)]
    must(not any("{" in text or LINE in text for text in everything) and len(set(everything)) == len(everything), "no slip, no line and nothing twice in any room")
    broken = [line for path in (HOME / "logs").glob("vibe_*.log") for line in path.read_text(errors="replace").splitlines() if "could not be shown" in line or "IntegrityError" in line]
    must(not broken, f"nothing of it in the logs {broken[:3]}")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


try:
    code = main()
except SystemExit as stop:
    print(f"BAD {stop}", flush=True)
    code = 1
finally:
    if talk.bad or code:
        for row in rows("SELECT session_id, created_at, author, type, substr(coalesce(nullif(content_text,''), content_json), 1, 200) FROM messages ORDER BY created_at, rowid"):
            print("   ", " ".join(map(str, row)), flush=True)
    for venv in (NEW, OLD):
        subprocess.run([f"{venv}/bin/vibe", "stop"], env=env(venv), capture_output=True, timeout=120)
raise SystemExit(code)
