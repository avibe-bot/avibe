"""Half B of avibe-bot/avibe#6972: a GPT answer that was cut goes on, on the installed service. What stands in the rows, on the page's
own reading, in the inbox, in Activity and in the outbox.

    python rows.py page|every|closed|matter|slips|long|concise|off|tools WORKDIR VENV
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, str(Path(__file__).parent))
import tape  # noqa: E402

LANE, WORK, VENV = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
SECRET = ("The connection to the model was lost", "Continue from its last words", "upstream_stream_read_error", "upstream stream read error", "Traceback", "stream disconnected")
bad, out = [], []


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


def steps(since):
    return [x["step"] for x in tape.SEEN[since:]]


def planned(case):
    if case.startswith(("TOOL-", "SEND-")):
        return ["tool call, attempt 1", "tool call, attempt 2", "answer after the tool"]
    n = 3 if case.startswith(("TWO", "SEAMS")) else 2
    return [f"part {i} of {n}" + (", asked to go on" if i > 1 else "") for i in range(1, n + 1)]


def looks(s, chat):
    """Everything of this chat that can be seen or is kept."""
    groups = s.api(f"sessions/{chat}/activity")["groups"]
    details = [s.api(f"sessions/{chat}/activity?group_id={urllib.parse.quote(g['id'])}") for g in groups]
    return dict(page=s.page(chat), activity=groups, details=details, inbox=s.api("inbox"),
                rows=s.rows("SELECT id, author, type, context_seq, content_text, metadata_json FROM messages WHERE session_id=? ORDER BY rowid", chat),
                deliveries=s.rows("SELECT state, count(*) AS n FROM message_deliveries WHERE session_id=? GROUP BY state", chat),
                turns=s.rows("SELECT state, terminal_outcome, settled_by FROM session_turns WHERE session_id=?", chat),
                letters=s.rows("SELECT count(*) AS n FROM agent_messages WHERE sender_session_id=? AND room_message_id IS NULL", chat))


def short(rows):
    return [(r["author"], r["type"], (r.get("text") if "text" in r else r["content_text"] or "")[:60].replace("\n", "/")) for r in rows]


def common(name, L, chat):
    """Whatever the case: nothing of the machinery shows, nothing waits, nothing was written to anybody."""
    seen = json.dumps([L["page"], L["activity"], L["details"], L["inbox"]], ensure_ascii=False)
    must(not (found := [w for w in SECRET if w in seen]), f"{name}: no hidden line and no raw error on the page, in Activity or in the inbox {found or ''}")
    must({d["state"] for d in L["deliveries"]} <= {"accepted"}, f"{name}: nothing is left waiting {L['deliveries'] if {d['state'] for d in L['deliveries']} - {'accepted'} else ''}")
    must(L["letters"][0]["n"] == 0, f"{name}: nothing in its outbox")
    kept = [r["id"] for r in L["rows"] if r["id"].startswith("continue:")]
    print(f"      rows {short([r for r in L['rows'] if not r['id'].startswith('continue:')])}; kept for the model alone: {len(kept)}; turns {[(t['state'], t['terminal_outcome']) for t in L['turns']]}; Activity {[(g['status'], [(r['kind'], r['text'][:24]) for r in g['rows']]) for g in L['details']]}", flush=True)
    out.append(dict(name=name, **L))


def shown(L):
    return [r for r in L["page"] if r["author"] != "user" and (r.get("text") or "").strip()]


def one(s, case, more=""):
    chat, since, before = s.new_chat(case), len(tape.SEEN), lines()
    s.say(chat, f"CASE-{case}, go on. {more}".strip())
    s.until(lambda: len(tape.SEEN) >= since + len(planned(case)), 120, f"{case}: all its requests")
    s.idle(chat)
    L, want = looks(s, chat), tape.EXPECTED.get(case) or tape.EXPECTED["TEXT-ZH"]
    must(steps(since) == planned(case), f"{case}: asked to go on, never from the start {steps(since) if steps(since) != planned(case) else ''}")
    have = shown(L)
    must([r["text"] for r in have] == [want], f"{case}: ONE answer, the expected text, {len(want)} characters" + ("" if [r["text"] for r in have] == [want] else f"\n      WANT {want!r}\n      HAVE {[(r['type'], r['text']) for r in have]!r}"))
    line = [x for x in L["inbox"]["sessions"] if x["session_id"] == chat]
    must([(x["preview_text"], x["unread_count"]) for x in line] == [(want, 1)], f"{case}: one line in the inbox, the whole answer, unread once" + ("" if [(x["preview_text"], x["unread_count"]) for x in line] == [(want, 1)] else f" {[(x['preview_text'][:80], x['unread_count']) for x in line]}"))
    if case.startswith("TOOL"):
        must(lines() - before == 1, f"{case}: the command ran once ({lines() - before})")
    common(case, L, chat)
    if not case.startswith(("TOOL", "SEND", "CODE", "INDENT", "SILENT", "PAIR", "LT")):  # words across the seam
        at = len(tape.rp.PARTS[case][0])
        words = want[at - 6: at + 6].strip()
        hits = json.dumps(s.api("search/messages?q=" + urllib.parse.quote(words)), ensure_ascii=False)
        must(chat in hits, f"{case}: the search finds {words!r}, words across the cut")
    return chat


def gaps(t0):
    """Seconds from each break to the next request, whoever is asked."""
    return [round(min((x["t"] for x in tape.SEEN if x["t"] >= at), default=9e9) - at, 2) for at in tape.BROKE if at >= t0]


def closed(s):
    """#7027: the connection simply closes. The chat goes on within a second; Vibey asks from the start again, on purpose."""
    whole = tape.rp.PARTS["CLOSE-ZH"][-1]
    for case, want in (("CLOSE-ZH", whole), ("TOOL-CLOSE", tape.rp.PARTS["TOOL"][0])):
        chat, since, before, t0 = s.new_chat(case), len(tape.SEEN), lines(), time.time()
        s.say(chat, f"CASE-{case}, go on.")
        s.until(lambda: tape.SEEN[since:] and tape.SEEN[-1]["ends"] == "whole" and s.api(f"sessions/{chat}/turn-state")["foreground"] == "idle", 150, f"{case}: the answer")
        s.idle(chat)
        L = looks(s, chat)
        have, wait = [r["text"] for r in shown(L)], gaps(t0)
        must(have == [want], f"{case}, one source: ONE answer, whole" + ("" if have == [want] else f"\n      HAVE {have!r}"))
        must(bool(wait) and max(wait) <= 1.5, f"{case}, one source: asked again {wait} s after the break")
        if case == "TOOL-CLOSE":
            must(lines() - before == 1, f"{case}: the command ran once ({lines() - before})")
        print("      steps", steps(since), flush=True)
        common(case, L, chat)
    port = 18982
    tape.serve(port, s.log)
    first = s.api("models/sources")["sources"][0]
    second = s.api("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name="Backup", base_url=f"http://127.0.0.1:{port}/v1", key="inert-6972-backup"))["source"]
    s.api(f"models/agents/vibey/chain?model={tape.MODEL}", {"hops": [{"source_id": each["id"], "model_id": tape.MODEL} for each in (first, second)]}, "PUT")
    tape.BACKUP.append(port)
    chat = s.new_chat("Backup")
    for n in (1, 2):
        since, t0 = len(tape.SEEN), time.time()
        s.say(chat, f"CASE-CLOSE-ZH, go on, number {n}.")
        s.until(lambda: tape.SEEN[since:] and tape.SEEN[-1]["ends"] == "whole" and s.api(f"sessions/{chat}/turn-state")["foreground"] == "idle", 150, f"backup {n}: the answer")
        s.idle(chat)
        L = looks(s, chat)
        ports, wait = ["first" if x["port"] != port else "backup" for x in tape.SEEN[since:]], gaps(t0)
        have = [r["text"] for r in shown(L)]
        must(have == [whole] * n, f"the first source breaks off every answer, message {n}: ONE answer, whole" + ("" if have == [whole] * n else f"\n      HAVE {have!r}"))
        must(ports == (["first", "backup"] if n == 1 else ["backup"]), f"message {n}: asked {ports}")
        must(not wait or max(wait) <= 1.5, f"message {n}: the backup was asked {wait} s after the break")
        common(f"backup {n}", L, chat)


SLIP = re.compile(r'\\?"(?:doing|next)\\?"\s*:|"(?:doing|next)"\s*:')


def matter(s):
    """Row 4 of rc47: a partner with an open matter. Stop in the middle, a restart in the middle, an ordinary end; a colleague waits for it."""
    for switch in ("+every", "+slip"):
        print("   ", s.vibe("bot", "speaking", switch, "on").strip()[:160].replace("\n", " "), flush=True)
    bot = s.api("bots", {"display_name": "Shop", "handle": "shop", "role": "Runs the shop", "model": tape.MODEL})["bot"]
    room, waiter, second = bot["session_id"], s.new_chat("Cards"), s.new_chat("Prices")
    print("      partner", bot["handle"], room, "| who waits", waiter, second, flush=True)

    def hand(sid):
        return {r["key"]: (r["line"], r["ended"]) for r in s.rows("SELECT key, line, ended FROM session_matters WHERE session_id=?", sid)}

    def standing(sid):
        return [r["name"] for r in s.rows("SELECT name FROM session_waits WHERE session_id=? AND came_with IS NULL AND heard IS NULL", sid)]

    def woken(sid):
        return sum(x["case"] == "M-FREE" and f"TO={sid}" in x["said"] for x in tape.SEEN)

    def told(sid):
        return [r["text"] for r in s.page(sid) if r["author"] != "user" and (r.get("text") or "").strip()]

    def ask(sid, case, words=""):
        s.say(sid, f"CASE-{case} {words}".strip())

    def open_still(name, words, calm=6, times=0):
        time.sleep(calm)
        h = hand(room)
        must(h.get("quote", (0, 1))[1] is None, f"{name}: the matter is open {h}")
        must(not woken(waiter) and "cards" in standing(waiter), f"{name}: who waits is not woken and still waits ({woken(waiter)}, {standing(waiter)})")
        n = sum(words in t for t in told(room))
        must(n == times, f"{name}: {words!r} was told him {n} times, {times} is right")
        no_slip(name)

    def no_slip(name):
        for sid in (room, waiter, second):
            L = looks(s, sid)
            seen = json.dumps([L["page"], L["activity"], L["details"], L["inbox"]], ensure_ascii=False)
            hit = SLIP.search(seen)
            must(not hit and not [w for w in SECRET if w in seen], f"{name}: no slip and no hidden line on the page, in Activity or in the inbox of {sid[:9]}" + (f" ...{seen[max(0, hit.start() - 160):hit.end() + 80]}" if hit else ""))
        must("doing" not in s.vibe("who", "--all").lower(), f"{name}: none in `vibe who`")

    say = lambda words: f"vibe send @TO@ <<'MSG_END'\n{words}\nMSG_END"  # noqa: E731
    end = '{"doing": {"%s": {"done": "%s"}}}'
    tape.SCRIPT.update({
        "M-OPEN": [("call", say("The offer is begun.")), ("text", '{"doing": {"quote": "writing the offer", "prices": "asking for the prices"}}')],
        "M-WAIT": [("call", say("I wait for it.")), ("text", '{"next": {"cards": {"after": "%s/quote", "message": "CASE-M-FREE TO=%s The offer is out, tell the user."}}}' % (room, waiter))],
        "M-WAITB": [("call", say("I wait for the prices.")), ("text", '{"next": {"list": {"after": "%s/prices", "message": "CASE-M-FREE TO=%s The prices are there, tell the user."}}}' % (room, second))],
        "M-FREE": [("call", say("It is done, go ahead.")), ("text", "{}")],
        "M-LONG": [("call", "sleep 40; echo sent"), ("call", say("STOPPED ONE")), ("text", end % ("quote", "the offer is out"))],
        "M-SLOW": [("call", "echo sent"), ("text", "The offer went out at noon and the customer has it now. " + end % ("quote", "the offer is out, the customer has it and will write back by Friday"))],
        "M-RUNS": [("call", "sleep 25; echo sent"), ("call", say("Still at it.")), ("text", "{}")],
        "M-CUT": [("call", say("The prices are in.")), ("text", end % ("prices", "all twelve prices are in the list, checked twice against the paper, nothing is missing"))],
        "M-END": [("call", say("The offer is out.")), ("text", end % ("quote", "the offer is out"))],
        "M-NEXT": [("call", say("Here I am.")), ("text", "{}")],
        "M-GIVE": [("call", f"vibe agent run --agent vibey --model {tape.MODEL} --title Sewing --message 'CASE-M-SEW the third one, please.'"), ("call", "vibe watch add --name bell --shell 'sleep 32; echo rang' --message 'CASE-M-RANG TO=shop The bell has rung.'"), ("call", say("Both are at work.")), ("text", '{"doing": {"third awning": "a colleague sews it"}}')],
        "M-SEW": [("call", "sleep 30; echo sewn >> /tmp/probe6972/sewn.txt"), ("call", say("CASE-M-SEWN TO=shop The third one is sewn.")), ("text", "{}")],
        "M-SEWN": [("call", say("Sewn and ready.")), ("text", end % ("third awning", "sewn"))],
        "M-RANG": [("call", say("The bell rang.")), ("text", "{}")],
    })
    ask(room, "M-OPEN")
    s.until(lambda: "quote" in hand(room), 60, "the matter is open")
    s.idle(room)
    ask(waiter, "M-WAIT")
    ask(second, "M-WAITB")
    s.until(lambda: standing(waiter) == ["cards"] and standing(second) == ["list"], 60, "both wait")
    s.idle(waiter), s.idle(second)
    open_still("at the start", "The offer is begun.", 1, 1)

    def press(name, case, when):
        since = len(tape.SEEN)
        ask(room, case)
        s.until(lambda: len(tape.SEEN) >= since + when, 60, f"{name}: it runs")
        time.sleep(2.5)
        print("      Stop:", str(s.api(f"sessions/{room}/cancel", {}))[:160], flush=True)
        tape.PACE[0] = 0.03
        s.idle(room)
        open_still(name, "STOPPED ONE")
        ask(room, "M-NEXT")
        s.until(lambda: any("Here I am." in t for t in told(room)), 60, f"{name}: the next message is answered")
        s.idle(room)
        open_still(name + ", after the next message", "STOPPED ONE", 1)

    press("STOP while a command runs", "M-LONG", 1)
    tape.PACE[0] = 0.35
    press("STOP while the slip is written", "M-SLOW", 2)

    for hard in (False, True):
        name = "KILLED while a command runs" if hard else "RESTART while a command runs"
        since = len(tape.SEEN)
        ask(room, "M-RUNS")
        s.until(lambda: len(tape.SEEN) > since, 60, f"{name}: it runs")
        time.sleep(4)
        s.again(hard)
        must(hand(room)["quote"][1] is None and not woken(waiter), f"{name}: right after it the matter is open, nobody is woken")
        s.until(lambda: len(tape.SEEN) > since + 1, 120, f"{name}: the Turn goes on")
        s.idle(room, 120)
        print("      steps", steps(since), "| turns", s.rows("SELECT state, terminal_outcome, settled_by FROM session_turns WHERE session_id=? ORDER BY created_at DESC LIMIT 2", room), flush=True)
        open_still(name, "Still at it.", times=2 if hard else 1)

    name = "RESTART while a colleague and a Watch are at work for it"  # rc49: the start asks another way for the Runs that are live
    ask(room, "M-GIVE")
    s.until(lambda: any(x["case"] == "M-SEW" for x in tape.SEEN) and any("Both are at work." in t for t in told(room)), 90, f"{name}: both have begun")
    time.sleep(6)
    s.again()
    print("      just after:", s.rows("SELECT run_type, status, callback_status FROM agent_runs WHERE created_at > ? ORDER BY created_at DESC LIMIT 6", "2026"), flush=True)
    s.until(lambda: any("Sewn and ready." in t for t in told(room)), 150, f"{name}: he is told of the work")
    s.until(lambda: any("The bell rang." in t for t in told(room)), 90, f"{name}: he is told of the Watch")
    s.idle(room)
    time.sleep(15)
    begun = lambda case: sum(x["case"] == case and " 1: " in x["step"] for x in tape.SEEN)  # noqa: E731
    must(sum("Sewn and ready." in t for t in told(room)) == 1 and begun("M-SEWN") == 1, f"{name}: the answer of the colleague woke it once and he was told once ({begun('M-SEWN')})")
    must(sum("The bell rang." in t for t in told(room)) == 1 and begun("M-RANG") == 1, f"{name}: the Watch woke it once and he was told once ({begun('M-RANG')})")
    must(hand(room).get("third awning", (0, 0))[1] == "done", f"{name}: its matter is done")
    others = [r["content_text"][:200] for r in s.rows("SELECT content_text FROM messages WHERE session_id=? AND author='harness'", room)]
    must(len(others) == 2, f"{name}: it heard two things from outside, no failure and nothing twice {others}")
    open_still(name, "Both are at work.", 1, 1)

    name, since = "RESTART while the slip is written", len(tape.SEEN)
    tape.PACE[0] = 0.03
    ask(room, "M-CUT")
    s.until(lambda: any("M-CUT 1" in x for x in steps(since)), 60, f"{name}: it runs")
    tape.PACE[0] = 0.5
    s.until(lambda: any("M-CUT 2" in x for x in steps(since)), 60, f"{name}: the slip begins")
    time.sleep(2)
    must(hand(room)["prices"][1] is None, f"{name}: before it the matter is open")
    s.again()
    tape.PACE[0] = 0.03
    s.until(lambda: hand(room)["prices"][1] == "done", 120, f"{name}: the matter moves once the Turn has ended")
    s.until(lambda: woken(second), 60, f"{name}: who waits is woken")
    s.idle(room), s.idle(second)
    must(told(second).count("It is done, go ahead.") == 1 and not standing(second), f"{name}: who waited told his user once {told(second)}")
    must(sum("The prices are in." in t for t in told(room)) == 1, f"{name}: the partner told him once")
    print("      steps", steps(since), flush=True)
    open_still(name + ", the other matter", "The prices are in.", times=1)

    name = "an ordinary end"
    ask(room, "M-END")
    s.until(lambda: hand(room)["quote"][1] == "done", 60, f"{name}: the matter is done")
    s.until(lambda: woken(waiter), 30, f"{name}: who waits is woken")
    s.idle(room), s.idle(waiter)
    must(told(waiter).count("It is done, go ahead.") == 1 and not standing(waiter), f"{name}: who waited told his user once {told(waiter)}")
    no_slip(name)
    counts = woken(waiter), woken(second)
    s.again()
    time.sleep(20)
    must((woken(waiter), woken(second)) == counts, f"after one more restart nobody is woken again {counts} {(woken(waiter), woken(second))}")
    must(told(waiter).count("It is done, go ahead.") == 1 and told(second).count("It is done, go ahead.") == 1, "and nobody tells it twice")
    news = s.rows("SELECT count(*) AS n FROM session_turns WHERE session_id IN (?, ?)", waiter, second)[0]["n"]
    must(news == 4, f"each of the two had two Turns, his message and the news ({news})")
    print("      page of the partner", [(r["author"], r["type"], (r.get("text") or "")[:50]) for r in s.page(room)], flush=True)


PLAN = """SELECT content_json FROM messages WHERE %s = 'turn_x' AND %ssession_id = 'ses_x' AND author = 'agent' AND context_seq IS NOT NULL
 AND (instr(content_json, 'doing') OR NOT instr(content_json, '"tool_call"')) ORDER BY context_seq"""


def waiting(s):
    """Row 3 of 3.3.0rc1 (gate deputy): a restart in the middle of a Turn, two messages of his waiting, a Task that falls due while
    nothing runs, an open matter somebody waits for. Each is done once, none twice, none lost. Then the same with the service killed."""
    from datetime import datetime, timedelta, timezone
    for switch in ("+every", "+slip"):
        s.vibe("bot", "speaking", switch, "on")
    room, waiter = s.api("bots", {"display_name": "Shop", "handle": "shop", "role": "Runs the shop", "model": tape.MODEL})["bot"]["session_id"], s.new_chat("Cards")
    say = lambda words: f"vibe send @TO@ <<'MSG_END'\n{words}\nMSG_END"  # noqa: E731
    tape.SCRIPT.update({
        "M-OPEN": [("call", say("The offer is begun.")), ("text", '{"doing": {"quote": "writing the offer"}}')],
        "M-WAIT": [("call", say("I wait for it.")), ("text", '{"next": {"cards": {"after": "%s/quote", "message": "CASE-M-FREE TO=%s The offer is out, tell the user."}}}' % (room, waiter))],
        "M-FREE": [("call", say("It is done, go ahead.")), ("text", "{}")],
        "M-END": [("call", say("The offer is out.")), ("text", '{"doing": {"quote": {"done": "the offer is out"}}}')],
    })
    told = lambda sid: [r["text"] for r in s.page(sid) if r["author"] != "user" and (r.get("text") or "").strip()]  # noqa: E731
    matter = lambda: {r["key"]: r["ended"] for r in s.rows("SELECT key, ended FROM session_matters WHERE session_id=?", room)}  # noqa: E731
    woken = lambda: sum(x["case"] == "M-FREE" and " 1: " in x["step"] for x in tape.SEEN)  # noqa: E731
    s.say(room, "CASE-M-OPEN")
    s.until(lambda: "quote" in matter(), 60, "the matter is open")
    s.idle(room)
    s.say(waiter, "CASE-M-WAIT")
    s.until(lambda: s.rows("SELECT 1 FROM session_waits WHERE session_id=?", waiter), 60, "somebody waits for it")
    s.idle(waiter)
    def service():
        """The processes of this service, without me and what starts me."""
        mine = {str(os.getpid()), str(os.getppid())}
        return {each for each in subprocess.run(["pgrep", "-f", f"{s.venv}/"], capture_output=True, text=True).stdout.split() if each not in mine}

    for k, name in ((1, "RESTART"), (2, "STOPPED"), (3, "KILLED")):
        since = len(tape.SEEN)
        s.say(room, f"CASE-W-BUSY{k} Run the long one, then tell me.")
        s.until(lambda: any(f"W-BUSY{k}: the long" in x["step"] for x in tape.SEEN[since:]), 60, f"{name}: the Turn runs")
        time.sleep(2)
        s.say(room, f"CASE-W-ONE{k} What is the first price?")
        s.say(room, f"CASE-W-TWO{k} And the second?")
        at = datetime.now(timezone.utc) + timedelta(seconds=14)
        print("      Task:", s.vibe("task", "add", "--name", f"noon{k}", "--at", at.isoformat(timespec="seconds"), "--session-id", room, "--message", f"CASE-W-DUE{k} TO=shop It is noon, tell the user.")[:200].replace("\n", " "), flush=True)
        before = s.rows("SELECT state, count(*) AS n FROM message_deliveries WHERE session_id=? GROUP BY state", room)
        must(not any(f"DONE-W-ONE{k}" in t or f"DONE-W-TWO{k}" in t for t in told(room)), f"{name}: both messages wait {before}")
        old, down = service(), datetime.now(timezone.utc)
        if name == "RESTART":  # by its own command, as an update does it; that command comes back before the old process is gone
            s.vibe("restart")
            s.until(lambda: not old & service(), 90, f"{name}: the old processes are gone")
        else:
            if name == "STOPPED":
                s.stop()
            else:
                subprocess.run(["kill", "-KILL", *old])
            s.until(lambda: not service(), 30, f"{name}: nothing runs")
            while datetime.now(timezone.utc) < at + timedelta(seconds=4):
                time.sleep(0.2)
            must(not service(), f"{name}: the Task fell due while nothing ran")
            s.vibe("start")
        s.ready()
        up = datetime.now(timezone.utc)
        must(not old & service(), f"{name}: every process is a new one ({len(old)} old, {len(service())} new)")
        print(f"      gone {down:%H:%M:%S}, due {at:%H:%M:%S}, back {up:%H:%M:%S}", flush=True)
        four = [f"DONE-W-{x}{k}" for x in ("BUSY", "ONE", "TWO", "DUE")]
        s.until(lambda: all(any(w in t for t in told(room)) for w in four), 240, f"{name}: all four are told {[t[:40] for t in told(room)][-8:]}")
        s.idle(room, 120)
        time.sleep(25)
        T, last = told(room), next((c for c in reversed(tape.COUNTED) if f"W-DUE{k}" in c or f"W-TWO{k}" in c), {})
        for w in four:
            must(sum(w in t for t in T) == 1, f"{name}: {w} was told him once ({sum(w in t for t in T)})")
            must(last.get(w.removeprefix("DONE-")) == 1, f"{name}: {w.removeprefix('DONE-')} stands once in its memory ({last.get(w.removeprefix('DONE-'))})")
        ran = Path("/tmp/probe6972/busy.txt").read_text().count(f"begun-W-BUSY{k}\n")
        must(ran == 1, f"{name}: the long command ran once ({ran})")
        must({r["state"] for r in s.rows("SELECT state FROM message_deliveries WHERE session_id=?", room)} == {"accepted"}, f"{name}: nothing is left waiting")
        runs = s.rows("SELECT run_type, status FROM agent_runs WHERE definition_id IN (SELECT id FROM run_definitions WHERE name=?)", f"noon{k}")
        must(len(runs) == 1, f"{name}: the Task has one run {runs}")
        must(matter() == {"quote": None} and not woken(), f"{name}: the matter is open, who waits is not woken ({matter()}, {woken()})")
        print("      steps", steps(since), "| turns", s.rows("SELECT state, terminal_outcome, settled_by FROM session_turns WHERE session_id=? ORDER BY created_at DESC LIMIT 5", room), flush=True)
    s.say(room, "CASE-M-END")
    s.until(lambda: woken() == 1, 90, "the matter ends, who waits is woken")
    s.idle(room), s.idle(waiter)
    had = len(told(room)), len(told(waiter)), len(tape.SEEN)
    s.again()
    time.sleep(25)
    must((len(told(room)), len(told(waiter)), len(tape.SEEN)) == had, f"one more restart: nobody is woken, nothing is told again {had} {(len(told(room)), len(told(waiter)), len(tape.SEEN))}")
    must(told(waiter).count("It is done, go ahead.") == 1 and matter()["quote"] == "done", f"the one who waited told his user once {told(waiter)}")
    seen = json.dumps([looks(s, x)[y] for x in (room, waiter) for y in ("page", "activity", "details", "inbox")], ensure_ascii=False)
    must(not [w for w in SECRET if w in seen], "no hidden line and no raw error is shown")


def last(s):
    """Row 3c of 3.3.0rc2 (gate deputy; #7134): a word of his in the last moment of a Turn, speaking on as on his Mac. Three while the last
    text is still written, three right after its last byte, five while the closing check runs, of these one with a restart behind it and
    one with the service killed. MUTE: that Turn had told him nothing yet, so the check has a line ready. Each is answered once, none shown twice."""
    for switch in ("+every", "+slip"):
        s.vibe("bot", "speaking", switch, "on")
    room = s.api("bots", {"display_name": "Shop", "handle": "shop", "role": "Runs the shop", "model": tape.MODEL})["bot"]["session_id"]
    delay, log = Path("/tmp/probe6972/closing.delay"), Path("/tmp/probe6972/closing.log")
    slip = '{"doing": {"awnings": "the third one is being sewn, the frame is ready, the customer from the harbour comes on Friday at ten to look at it"}}'
    page = lambda: s.page(room)  # noqa: E731
    told = lambda: [r["text"] for r in page() if r["author"] != "user" and (r.get("text") or "").strip()]  # noqa: E731

    def service():
        mine = {str(os.getpid()), str(os.getppid())}
        return {each for each in subprocess.run(["pgrep", "-f", f"{s.venv}/"], capture_output=True, text=True).stdout.split() if each not in mine}

    def tight(test, seconds, what):
        end = time.time() + seconds
        while not (value := test()):
            if time.time() > end:
                raise SystemExit(f"not within {seconds} s: {what}")
            time.sleep(0.005)
        return value

    def marks(word):
        lines = [x.split(" ", 1) for x in log.read_text().splitlines()] if log.exists() else []
        return [(float(t), what) for t, what in lines if what.startswith(word)]

    plan = [("A1", "text", 0.7), ("A2", "text", 0.4), ("A3", "text", 0.2), ("A4", "end", 0), ("A5", "end", 0.03), ("A6", "end", 0.1),
            ("A7", "after", None), ("MUTE8", "before", None), ("MUTE9", "after", None), ("MUTE10", "after", "restart"), ("MUTE11", "after", "kill")]
    tape.ENDS[0] = slip
    for n, (first, kind, extra) in enumerate(plan, 1):
        first, word, since = f"W-{first}", f"W-X{n}", len(tape.SEEN)
        name = f"{n} {first} {kind}" + (f", then {extra}" if isinstance(extra, str) else f" {extra} s" if extra is not None else "")
        log.unlink(missing_ok=True)
        if kind in ("before", "after"):
            delay.write_text(f"{kind} 2.5")
        begun = s.rows("SELECT count(*) AS n FROM session_turns WHERE session_id=?", room)[0]["n"]
        tape.PACE[0] = 0.1 if kind == "text" else 0.02
        s.say(room, f"CASE-{first} question {n}, please.")
        if kind in ("text", "end"):
            tight(lambda: any("nothing is owed" in x["step"] for x in tape.SEEN[since:]), 60, f"{name}: the last text begins")
            whole, t0 = len(tape.WHOLE), next(x["t"] for x in tape.SEEN[since:] if "nothing is owed" in x["step"])
            if kind == "text":
                time.sleep(max(0, t0 + (len(slip) // 9 + 8) * tape.PACE[0] - extra - time.time()))
                must(len(tape.WHOLE) == whole, f"{name}: its last text is still being written")
            else:
                tight(lambda: len(tape.WHOLE) > whole, 30, f"{name}: the last byte is out")
                time.sleep(extra)
        else:
            tight(lambda: marks("open"), 60, f"{name}: the closing check runs")
        sent = time.time()
        s.say(room, f"CASE-{word} and one more thing, number {n}.")
        there = time.time()
        if kind in ("before", "after") and not extra:
            tight(lambda: marks("shut"), 30, f"{name}: the check ends")
            must(marks("open")[0][0] < sent and there < marks("shut")[0][0], f"{name}: the word was taken in while the check ran ({marks('shut')[0][1]}, {marks('shut')[0][0] - there:.1f} s left)")
        delay.unlink(missing_ok=True)
        if isinstance(extra, str):
            must(not marks("shut"), f"{name}: the service goes down while the check runs")
            old = service()
            if extra == "restart":
                s.vibe("restart")
            else:
                subprocess.run(["kill", "-KILL", *old])
                s.until(lambda: not service(), 30, f"{name}: nothing runs")
                s.vibe("start")
            s.until(lambda: not old & service(), 90, f"{name}: every process is a new one")
            s.ready()
        both = [f"DONE-{first}", f"DONE-{word}"]
        s.until(lambda: all(any(w in t.split() for t in told()) for w in both), 180, f"{name}: both are answered {[t[:40] for t in told()][-4:]}")
        s.idle(room, 120)
        time.sleep(3)
        P, T, held = page(), told(), next((c for c in reversed(tape.COUNTED) if word in c), {})
        must([sum(w in t.split() for t in T) for w in both] == [1, 1], f"{name}: each is answered once {[sum(w in t.split() for t in T) for w in both]}")
        his = [r["text"] for r in P if r["author"] == "user"]
        must([sum(f"CASE-{w} " in t for t in his) for w in (first, word)] == [1, 1], f"{name}: each of his two stands once on the page")
        must([held.get(w) for w in (first, word)] == [1, 1], f"{name}: each stands once in the memory {[held.get(w) for w in (first, word)]}")
        must(not [t for t in T if "MUTED-" in t], f"{name}: what it wrote for nobody is not shown beside the answer")
        turns = s.rows("SELECT count(*) AS n FROM session_turns WHERE session_id=?", room)[0]["n"] - begun
        print(f"      {turns} Turn(s); steps {steps(since)}", flush=True)
    must({r["state"] for r in s.rows("SELECT state FROM message_deliveries WHERE session_id=?", room)} == {"accepted"}, "nothing is left waiting")
    had = len(told()), len(tape.SEEN)
    s.again()
    time.sleep(20)
    must((len(told()), len(tape.SEEN)) == had, f"one more restart: nothing is told or asked again {had} {(len(told()), len(tape.SEEN))}")
    L = looks(s, room)
    seen = json.dumps([L["page"], L["activity"], L["details"], L["inbox"]], ensure_ascii=False)
    must(not SLIP.search(seen) and not [w for w in (*SECRET, "nobody reads the final message") if w in seen], "no slip, no line of the machinery and no raw error is shown")


def starts(s):
    """Twelve starts of an installed service, nobody asks for its engine: is it up by itself, and if not (two installations crossed, seen
    on 3.3.0rc1 and rc49, 12-30), what does the next message of a person get, and how long after?"""
    s.vibe("bot", "speaking", "+every", "on")
    chat = s.new_chat("Starts")
    down = 0
    for n in range(12):
        tape.SCRIPT[f"M-S{n}"] = [("call", f"vibe send @TO@ <<'MSG_END'\nHere, {n}.\nMSG_END"), ("text", "Done.")]
        if n % 2:
            s.vibe("restart")
            time.sleep(6)
        else:
            s.stop()
            s.vibe("start")
        s.until(lambda: s.api("version")["current"], 90, "the service answers")
        t0, up = time.time(), None
        while time.time() - t0 < 25 and up is None:
            try:
                status = s.api("models/runtime/status")["runtime"]["status"]
                up = round(time.time() - t0, 1) if status.get("health") == "ok" else None
            except (OSError, RuntimeError, ValueError, KeyError) as error:
                status = str(error)[:200]
            time.sleep(0.5)
        down += up is None
        sent = time.time()
        s.say(chat, f"CASE-M-S{n}")
        s.until(lambda: any(r["author"] != "user" and (r.get("text") or "").startswith(f"Here, {n}.") for r in s.page(chat)), 240, f"start {n}: the message is answered, engine {status}")
        print(f"READ {s.version} start {n}: engine up after {up} s; the answer after {time.time() - sent:.1f} s" + ("" if up is not None else f"   ENGINE NOT UP BY ITSELF {str(status)[:300]}"), flush=True)
        s.idle(chat)
    must(True, f"twelve starts, the engine was not up by itself {down} times, every message was answered")


def calm(s, seconds=180):
    """Until the service has done whatever it does after its start."""
    def used():
        ids = subprocess.run(["pgrep", "-f", f"{s.venv}/"], capture_output=True, text=True).stdout.split()
        out = subprocess.run(["ps", "-o", "cputimes=", "-p", ",".join(ids)], capture_output=True, text=True).stdout.split()
        return sum(map(int, out))
    end, last, still = time.time() + seconds, used(), 0
    while time.time() < end and still < 4:
        time.sleep(3)
        now = used()
        still, last = (still + 1 if now - last <= 1 else 0), now
    return still >= 4


def timeline(t0, t1, sent):
    """Where the time goes: every pause of the service between two statements, by process."""
    import os
    for f in Path(os.environ["HALFB_SQL"]).parent.glob(Path(os.environ["HALFB_SQL"]).name + ".*"):
        mine = [(float(x.split(" ", 1)[0]), x.split(" ", 1)[1].strip()) for x in f.read_text(errors="replace").splitlines() if " " in x and re.match(r"\d+\.", x)]
        mine = [(t, q) for t, q in mine if t0 <= t <= t1]
        if not mine:
            continue
        print(f"      SQL {f.suffix}: {len(mine)} statements from {mine[0][0] - sent:+.2f} to {mine[-1][0] - sent:+.2f} s", flush=True)
        gaps = sorted(((b[0] - a[0], a, b) for a, b in zip(mine, [*mine[1:], (t1, "THE REQUEST ARRIVES")])), key=lambda g: -g[0])[:9]
        for wait, a, b in sorted(gaps, key=lambda g: g[1][0]):
            print(f"        {a[0] - sent:+.2f} s, {wait * 1000:4.0f} ms: {a[1][:230]}  ->  {b[1][:90]}", flush=True)


def long(s):
    """The reason for rc48: in a chat with some 60,000 entries, with the slip on, a message in the last second of a Turn and one right after its end."""
    import os
    entries, chars, rounds = int(os.environ.get("ENTRIES") or 60000), int(os.environ.get("CHARS") or 4000), int(os.environ.get("ROUNDS") or 7)
    for switch in ("+every", "+slip"):
        s.vibe("bot", "speaking", switch, "on")
    room = s.api("bots", {"display_name": "Shop", "handle": "shop", "role": "Runs the shop", "model": tape.MODEL})["bot"]["session_id"]
    say = lambda words: ("call", f"vibe send @TO@ <<'MSG_END'\n{words}\nMSG_END")  # noqa: E731
    slip = '{"doing": {"awnings": "the third one is being sewn, the frame is ready, the customer from the harbour comes on Friday at ten to look at it and brings the colours"}}'
    tape.SCRIPT["M-FIRST"] = [("call", "date"), ("call", "ls"), ("call", "date +%Y"), ("call", "pwd"), say("It is begun."), ("text", slip)]
    for n in range(rounds + 1):
        tape.SCRIPT[f"M-L{n}"] = [say(f"Round {n}."), ("text", slip)]
        tape.SCRIPT[f"M-A{n}"] = [say(f"Answer A{n}."), ("text", "{}")]
        tape.SCRIPT[f"M-B{n}"] = [say(f"Answer B{n}."), ("text", "{}")]
    s.say(room, "CASE-M-FIRST")
    s.until(lambda: len(tape.SEEN) >= 6, 60, "the first Turn")
    s.idle(room)
    s.stop()
    t0 = time.time()
    print("      " + s.python(str(Path(__file__).parent / "grow.py"), room, str(entries), str(chars), *(["scatter"] if os.environ.get("COLD") else [])).strip().replace("\n", "\n      "), flush=True)
    print(f"      grown in {time.time() - t0:.0f} s", flush=True)
    s.vibe("start")
    s.ready()
    print("      calm:", calm(s), flush=True)
    turn = s.python("from storage.models import MESSAGE_TURN_ID_SQL; print(MESSAGE_TURN_ID_SQL)").strip()
    for name, plus in (("as it was", ""), ("repaired", "+")):
        plan = [r["detail"] for r in s.rows("EXPLAIN QUERY PLAN " + PLAN % (turn, plus))]
        t0 = time.time()
        s.rows((PLAN % (turn, plus)).replace("'ses_x'", "?"), room)
        print(f"      the query {name}: {(time.time() - t0) * 1000:.0f} ms, {plan}", flush=True)
    if os.environ.get("COLD"):  # As on a machine whose memory is full of other things: what was read from the file does not stay in it.
        subprocess.Popen(["sudo", "sh", "-c", "while kill -0 %d 2>/dev/null; do echo 1 > /proc/sys/vm/drop_caches; sleep 0.1; done" % os.getpid()])
        time.sleep(1)
        for name, plus in (("as it was", ""), ("repaired", "+")):
            for _ in (1, 2):
                t0 = time.time()
                s.rows((PLAN % (turn, plus)).replace("'ses_x'", "?"), room)
                print(f"      with an empty file cache, the query {name}: {(time.time() - t0) * 1000:.0f} ms", flush=True)
    tape.PACE[0] = 0.1
    took = {"A": [], "B": []}

    def read(word, sent):
        s.until(lambda: any(x["case"] == word for x in tape.SEEN), 90, f"{word} is read")
        return round(next(x["t"] for x in tape.SEEN if x["case"] == word) - sent, 2)

    for n in range(rounds + 1):  # the first round is not counted: it opens the chat
        since = len(tape.SEEN)
        s.say(room, f"CASE-M-L{n}")
        s.until(lambda: len(tape.SEEN) >= since + 2, 90, f"round {n}: the slip begins")
        begun, length = tape.SEEN[-1]["t"], (len(slip) // 9 + 8) * tape.PACE[0]
        time.sleep(max(0, begun + length - 0.7 - time.time()))
        whole = len(tape.WHOLE)
        sent = time.time()
        s.say(room, f"CASE-M-A{n}")
        a = read(f"M-A{n}", sent)
        left = round((tape.WHOLE[whole] if len(tape.WHOLE) > whole else time.time()) - sent, 2)
        s.until(lambda: any(x["case"] == f"M-A{n}" and "2: text" in x["step"] for x in tape.SEEN), 90, f"round {n}: the last text of its Turn")
        whole = len(tape.WHOLE)
        s.until(lambda: len(tape.WHOLE) > whole, 30, "that text is out")
        time.sleep(0.15)
        sent = time.time()
        s.say(room, f"CASE-M-B{n}")
        b = read(f"M-B{n}", sent)
        if os.environ.get("SQLLOG") and n in (1, 2):
            timeline(sent - 0.2, sent + b, sent)
        s.idle(room)
        if n:
            took["A"].append(a), took["B"].append(b)
        print(f"READ {s.version} round {n}: in the last second {a} s (the slip had {left} s to go), right after the end {b} s" + ("" if n else "  not counted"), flush=True)
    for key, name in (("A", "a message in the last second, while the slip is written"), ("B", "a message right after the end of a Turn")):
        must(sum(x <= 2 for x in took[key]) == rounds, f"{name}: read within two seconds {sum(x <= 2 for x in took[key])} of {rounds}: {took[key]}")
    texts = [r["text"] for r in s.page(room) if r["author"] == "agent"]
    want = [w for n in range(rounds + 1) for w in (f"Round {n}.", f"Answer A{n}.", f"Answer B{n}.")]
    must([t for t in texts if t in want] == want[-len([t for t in texts if t in want]):] and len(set(texts)) == len(texts), f"each was answered once, in order ({len(texts)} on the page)")
    seen = json.dumps(s.page(room), ensure_ascii=False)
    must(not SLIP.search(seen), "no slip on the page")


def slips(s):
    """What Opus 5.6, GPT-6.3 and Gemini 4 Neon really wrote as their last messages (12-30, three Turns each, made-up shop): taken by the installed service."""
    for switch in ("+every", "+slip"):
        s.vibe("bot", "speaking", switch, "on")
    real = json.loads((Path(__file__).parent / "slips.json").read_text())

    def hand(sid):
        return {r["name"]: (r["line"], r["ended"]) for r in s.rows("SELECT name, line, ended FROM session_matters WHERE session_id=?", sid)}

    for k, (who, finals) in enumerate(real.items(), 1):
        chat, waiter = s.new_chat(who), s.new_chat("Waits for " + who)
        (name, line), = json.loads(finals[0][finals[0].index("{"):])["doing"].items()
        for n, words in enumerate(finals, 1):
            tape.SCRIPT[f"M-R{k}{n}"] = [("call", f"vibe send @TO@ <<'MSG_END'\nSaid {k}.{n}.\nMSG_END"), ("text", words)]
        tape.SCRIPT[f"M-W{k}"] = [("call", "vibe send @TO@ <<'MSG_END'\nI wait.\nMSG_END"), ("text", json.dumps({"next": {"go": {"after": f"{chat}/{name}", "message": f"CASE-M-F{k} TO={waiter} It is over."}}}, ensure_ascii=False))]
        tape.SCRIPT[f"M-F{k}"] = [("call", "vibe send @TO@ <<'MSG_END'\nIt is over, go ahead.\nMSG_END"), ("text", "{}")]

        def woken():
            return sum(x["case"] == f"M-F{k}" for x in tape.SEEN) // 2

        for n in (1, 2, 3):
            since = len(tape.SEEN)
            s.say(chat, f"CASE-M-R{k}{n}")
            s.until(lambda: len(tape.SEEN) >= since + 2, 60, f"{who} {n}: its two requests")
            s.idle(chat)
            h = hand(chat)
            must(list(h) == [name] and h[name][1] == ("done" if n == 3 else None), f"{who}, Turn {n}: {'the matter is done' if n == 3 else 'one matter, open'} {h}")
            if n == 1:
                s.say(waiter, f"CASE-M-W{k}")
                s.until(lambda: s.rows("SELECT name FROM session_waits WHERE session_id=? AND came_with IS NULL AND heard IS NULL", waiter), 60, f"{who}: a colleague waits for {name!r}")
                s.idle(waiter)
            if n == 2:
                must(not woken(), f"{who}, Turn 2: nobody is woken")
        s.until(woken, 40, f"{who}: who waits is woken")
        s.idle(waiter)
        texts = [r["text"] for r in s.page(waiter) if r["author"] != "user" and (r.get("text") or "").strip()]
        must(woken() == 1 and texts.count("It is over, go ahead.") == 1, f"{who}: who waits was woken once and told his user once")
        for sid in (chat, waiter):
            L = looks(s, sid)
            seen = json.dumps([L["page"], L["activity"], L["details"], L["inbox"]], ensure_ascii=False)
            prose = [w for w in (f[:f.index("{")].strip()[:40] for f in finals) if w and w in seen]
            hit = re.search(r'\\?"(?:doing|next)\\?"\s*:', seen)
            must(not hit and not prose, f"{who}: no slip and nothing beside it on the page, in Activity or in the inbox" + (f" {prose} ...{seen[max(0, hit.start() - 160):hit.end() + 80] if hit else ''}" if hit or prose else ""))
        said = [r["text"] for r in s.page(chat) if r["author"] != "user" and (r.get("text") or "").strip()]
        must(said == [f"Said {k}.{n}." for n in (1, 2, 3)], f"{who}: he has read the three messages and nothing else {said}")
        turns = s.rows("SELECT count(*) AS n FROM session_turns WHERE session_id=?", chat)[0]["n"]
        must(turns == 3 and sum(x["case"].startswith(f"M-R{k}") for x in tape.SEEN) == 6, f"{who}: three Turns, two requests each, no line came back ({turns})")


def lines():
    return len(Path("/tmp/probe6972/tool-runs.txt").read_text().splitlines())


def between(s):
    for lang in ("ZH", "EN"):
        both, name = tape.BETWEEN[lang], f"TWEEN-{lang}, his message while the first part is written, sent with 'send now'"
        chat, since = s.new_chat(name[:8]), len(tape.SEEN)
        tape.PACE[0] = 0.8 if lang == "ZH" else 0.3
        s.say(chat, f"CASE-TWEEN-{lang}, go on.")
        s.until(lambda: len(tape.SEEN) > since, 60, "the first part begins")
        time.sleep(1.5)
        s.say(chat, both["his"])
        waits = s.until(lambda: s.api(f"sessions/{chat}/queue")["queued"], 20, "his message waits")
        print("      send now:", json.dumps(s.api(f"sessions/{chat}/queue/{waits[0]['id']}/send-now", {}), ensure_ascii=False)[:200], flush=True)
        s.until(lambda: "his message in between" in steps(since), 60, f"{name}: his message is read {steps(since)}")
        tape.PACE[0] = 0.03
        s.idle(chat)
        L = looks(s, chat)
        texts = [r["text"] for r in shown(L)]
        must([marks(r) for r in shown(L)][:1] == [{"unfinished": True}] or bool(marks(shown(L)[0])), f"{name}: the first part is marked unfinished")
        must(texts == [both["first"], both["answer"]], f"{name}: the first part stands once, then the answer to his message, once" + ("" if texts == [both["first"], both["answer"]] else f"\n      HAVE {[(r['type'], r['text']) for r in shown(L)]!r}"))
        print("      steps", steps(since), "| as", [(r["type"], marks(r)) for r in shown(L)], flush=True)
        common(name, L, chat)
        name = f"TWEEN-{lang}, his message once the second part has begun, it waits its turn"
        chat, since = s.new_chat(name[:8]), len(tape.SEEN)
        tape.GO.clear(), tape.HELD.clear()
        s.say(chat, f"CASE-TWEEN-{lang}, go on. HOLD-SECOND")
        s.until(tape.HELD.is_set, 60, "the second part is asked for")
        s.say(chat, both["his"])
        time.sleep(1.5)
        tape.GO.set()
        s.until(lambda: "his message in between" in steps(since), 60, f"{name}: his message is read {steps(since)}")
        s.idle(chat)
        L = looks(s, chat)
        whole = both["first"] + tape.second(lang)
        texts = [r["text"] for r in shown(L)]
        must(texts == [whole, both["answer"]], f"{name}: the whole answer stands once, then the answer to his message, once" + ("" if texts == [whole, both["answer"]] else f"\n      HAVE {[(r['type'], r['text']) for r in shown(L)]!r}"))
        print("      steps", steps(since), "| as", [(r["type"], marks(r)) for r in shown(L)], flush=True)
        common(name, L, chat)


def marks(r):
    return {k: v for k, v in (r.get("metadata") or {}).items() if v and re.search("unfinish|interrupt|partial", k)}


def stopped(s):
    first = tape.rp.PARTS["TEXT-ZH"][0]
    for name, words, pace in (("STOP before the second part begins", "HOLD-SECOND", 0.03), ("STOP in the middle of the second part", "", 0.4)):
        chat, since = s.new_chat("Stop"), len(tape.SEEN)
        tape.GO.clear(), tape.HELD.clear()
        s.say(chat, f"CASE-TEXT-ZH, go on. {words} {name}")
        s.until(lambda: len(tape.SEEN) >= since + 2, 60, "the second part is asked for")
        tape.PACE[0] = pace
        time.sleep(1 if words else 3.2)
        print("      Stop:", s.api(f"sessions/{chat}/cancel", {}), flush=True)
        time.sleep(1)
        tape.GO.set()
        tape.PACE[0] = 0.03
        s.idle(chat)
        L = looks(s, chat)
        have = shown(L)
        must(len(have) == 1 and have[0]["text"].startswith(first), f"{name}: the first part stands there, once {[(r['type'], len(r['text'])) for r in have]}")
        must(bool(have) and bool(marks(have[0])), f"{name}: marked unfinished {[marks(r) for r in have]}")
        must(not [r for r in L["rows"] if r["type"] in ("result", "error")], f"{name}: no finished answer and no error in the rows")
        print("      stands", [(r["type"], r["text"][-40:]) for r in have], "| steps", steps(since), flush=True)
        common(name, L, chat)
        since = len(tape.SEEN)
        s.say(chat, "CASE-TEXT-EN, go on.")
        s.until(lambda: len(tape.SEEN) >= since + 2, 60, "the next message is answered")
        s.idle(chat)
        texts = [r["text"] for r in shown(looks(s, chat))]
        must(texts[-1:] == [tape.EXPECTED["TEXT-EN"]] and len(texts) == 2, f"{name}: the next message gets its own whole answer, the old part does not come back")


def slack(s):
    import slackd
    s.until(slackd.connected, 60, "the service has opened its line to Slack")
    cases = ("TWO-ZH", "PAIR-EN", "TEXT-ZH", "TWEEN-ZH") if LANE == "concise" else ("TWO-EN", "SEAMS-EN", "LT-EN", "TWEEN-EN")
    for case in cases:
        since, calls = len(tape.SEEN), len(slackd.CALLS)
        slackd.LIVE.clear()
        tape.PACE[0] = 0.4 if case.startswith("TWEEN") else 0.03
        first = slackd.dm(f"CASE-{case}, go on.")
        if case.startswith("TWEEN"):
            both = tape.BETWEEN[case[-2:]]
            s.until(lambda: len(tape.SEEN) > since, 60, "the first part begins")
            time.sleep(1.2)
            slackd.dm(both["his"], first)
            time.sleep(0.4)
            tape.PACE[0] = 0.03 if case == "TWEEN-ZH" else 0.2
            s.until(lambda: "his message in between" in steps(since), 90, f"{case}: his message is read {steps(since)}")
            tape.PACE[0] = 0.03
            s.until(lambda: any(slackd.text_of(p)[0] == both["answer"] for p in slackd.LIVE.values()) or time.time() - tape.SEEN[-1]["t"] > 40, 60, f"{case}: the answer to his message")
            want = [both["first"] + (tape.second(case[-2:]) if len(steps(since)) == 3 else ""), both["answer"]]  # joined the running Turn, or waited for the next
        else:
            s.until(lambda: len(tape.SEEN) >= since + len(planned(case)), 90, f"{case}: all its requests {steps(since)}")
            must(steps(since) == planned(case), f"{case}: asked to go on, never from the start {steps(since) if steps(since) != planned(case) else ''}")
            want = [tape.EXPECTED[case]]
        time.sleep(6)
        mine = slackd.CALLS[calls:]
        live = [slackd.text_of(p) for p in slackd.LIVE.values()]
        have = [body for body, _ in live]
        must(have == want, f"{case}, Slack {LANE}: {'ONE message' if len(want) == 1 else 'the first part, then his answer'}, the expected text" + ("" if have == want else f"\n      WANT {want!r}\n      HAVE {have!r}"))
        must("\n\n" not in "".join(have) or "\n\n" in "".join(want), f"{case}, Slack {LANE}: no empty line at a seam")
        every = json.dumps([c["data"] for c in mine], ensure_ascii=False)
        must(not (found := [w for w in SECRET if w in every]), f"{case}, Slack {LANE}: no hidden line and no raw error in any call {found or ''}")
        parts = [w for w in want for c in mine if c["method"] == "chat.postMessage" and slackd.text_of(c["data"])[0] == w]
        must(len(parts) == len(want), f"{case}, Slack {LANE}: each text was sent once ({len(parts)} of {len(want)})")
        chat = s.rows("SELECT session_id FROM messages WHERE platform='slack' AND author='user' AND content_text LIKE ? ORDER BY rowid DESC", f"%CASE-{case}%")[0]["session_id"]
        rows = s.rows("SELECT id, author, type, content_text FROM messages WHERE session_id=? ORDER BY rowid", chat)
        print(f"      calls {[(c['method'], len(slackd.text_of(c['data'])[0])) for c in mine if c['method'].startswith('chat.')]}; beside {[b for _, b in live if b]}; rows {short([r for r in rows if not r['id'].startswith('continue:')][-6:])}", flush=True)
        out.append(dict(name=case, calls=mine, rows=rows))


SLOW = '''
import sys, threading, time
def _slow():
    here = "/tmp/probe6972/"
    while True:
        owner = getattr(sys.modules.get("modules.agents.vibey.agent"), "VibeyAgent", None)
        if owner is not None and hasattr(owner, "_bring_back"):
            break
        time.sleep(0.05)
    real = owner._bring_back
    def _bring_back(self, run, message):
        "the product's own closing check, untouched; only its end or its beginning is held for some seconds, where a file says so"
        try:
            when, seconds = open(here + "closing.delay").read().split()
        except (OSError, ValueError):
            return real(self, run, message)
        note = lambda what: open(here + "closing.log", "a").write(f"{time.time()} {what}\\n")
        if when == "before":
            note("open")
            time.sleep(float(seconds))
        line = real(self, run, message)
        if when == "after":
            note("open")
            time.sleep(float(seconds))
        note("shut " + ("with a line" if line else "without a line"))
        return line
    owner._bring_back = _bring_back
threading.Thread(target=_slow, daemon=True).start()
'''


HOOK = '''
import os
if os.environ.get("HALFB_SQL"):
    try:
        import time
        from sqlalchemy import event
        from sqlalchemy.engine import Engine
        def seen(conn, cursor, statement, parameters, context, executemany, _f=[None]):
            _f[0] = _f[0] or open(os.environ["HALFB_SQL"] + "." + str(os.getpid()), "a", buffering=1)
            _f[0].write(str(time.time()) + " " + " ".join(statement.split())[:400] + "\\n")
        event.listen(Engine, "before_cursor_execute", seen)
    except ImportError:
        pass
'''


def tools(s, sql):
    """Nothing is cut: what does the change cost an ordinary answer with three commands?"""
    chat = s.new_chat("Tools")
    for turn in range(1, 4):
        since, before, t0 = len(tape.SEEN), lines(), time.time()
        s.say(chat, f"CASE-TOOLS, go on, number {turn}.")
        end = time.time() + 90
        while "answer after the tools" not in steps(since) and time.time() < end:
            time.sleep(0.2)
        time.sleep(4)
        t1 = time.time()
        said = []
        for f in Path(sql).parent.glob(Path(sql).name + ".*"):
            mine = [line.split(" ", 1)[1] for line in f.read_text().splitlines() if t0 <= float(line.split(" ", 1)[0]) <= t1]
            said.append((sum("agent_events" in x for x in mine), mine))
        mine = max(said, key=lambda x: x[0])[1] if said else []  # the process that runs the Turn
        reads = [x for x in mine if x.upper().startswith(("SELECT", "WITH"))]
        must(steps(since) == ["tool 1 of 3", "tool 2 of 3", "tool 3 of 3", "answer after the tools"], f"uncut, turn {turn}: four requests {steps(since)}")
        must(lines() - before == 2, f"uncut, turn {turn}: each command ran once ({lines() - before} of 2 counted ones)")
        L = looks(s, chat)
        texts = [r["text"] for r in shown(L)]
        must(texts == [tape.EXPECTED["TEXT-ZH"]] * turn, f"uncut, turn {turn}: one answer a message, nothing told twice")
        kinds = {t: sum(bool(re.search(rf"\b(?:FROM|JOIN) {t}\b", x)) for x in reads) for t in ("messages", "agent_events", "session_turns", "message_deliveries")}
        print(f"READS {s.version} turn {turn}: {len(reads)} of {len(mine)} statements; {kinds}; for a kept part: {sum('continue:' in x for x in mine)}", flush=True)
        if turn == 3:
            common("uncut", L, chat)


def restarts(s, way):
    """List A of 3.3.0rc4 (#7101): restarts of the service by `vibe restart` or by the button (Settings, Service), as the page presses it.
    What runs gets 30 seconds to finish; what lasts longer goes on afterwards. Each word of his is answered once, in order; each command
    runs once; a word written while it restarts is taken in. way: command | button | frozen | rc1"""
    import signal
    import threading
    for switch in ("+every", "+slip"):
        s.vibe("bot", "speaking", switch, "on")
    room = s.api("bots", {"display_name": "Shop", "handle": "shop", "role": "Runs the shop", "model": tape.MODEL})["bot"]["session_id"]
    busy, new_venv, table = Path("/tmp/probe6972/busy.txt"), VENV, []
    told = lambda: [r["text"] for r in s.page(room) if r["author"] != "user" and (r.get("text") or "").strip()]  # noqa: E731

    def service():
        mine = {str(os.getpid()), str(os.getppid())}
        return {each for each in subprocess.run(["pgrep", "-f", f"{s.venv}/"], capture_output=True, text=True).stdout.split() if each not in mine}

    def main_pid():
        return int(json.loads((s.home / "runtime" / "status.json").read_text())["service_pid"] or 0)

    def press(by):
        t = time.time()
        if by == "button":
            print("      button:", json.dumps(s.api("control", {"action": "restart"}))[:200], flush=True)
        else:
            print("      command:", s.vibe("restart").strip().replace("\n", " | ")[:200], flush=True)
        return t

    class Watcher(threading.Thread):
        """Asks the page's own version call every tenth of a second: how long nobody answers."""
        def __init__(self):
            super().__init__(daemon=True)
            self.seen, self.over = [], False

        def run(self):
            import urllib.request
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            while not self.over:
                t = time.time()
                try:
                    opener.open("http://127.0.0.1:5123/api/version", timeout=2).read()
                    self.seen.append((t, True))
                except Exception:
                    self.seen.append((t, False))
                time.sleep(0.1)

        def gap(self):
            down = [t for t, ok in self.seen if not ok]
            return round(max(down) - min(down), 1) if down else 0.0

    tape.THERE[0] = lambda word: any(word in t.split() for t in told())

    def runs(pid):
        return Path(f"/proc/{pid}").exists()

    def back(pid, name, t0, seconds=170):
        """A command that goes on has a process of its own under the same path, so the service itself is what is looked at."""
        s.until(lambda: not runs(pid) and main_pid() not in (0, pid), seconds, f"{name}: the old service is gone")
        s.until(lambda: s.api("version")["current"], 120, f"{name}: it answers again")
        s.ready()
        return round(time.time() - t0, 1)

    def job():
        d = json.loads((s.home / "runtime" / "restart_status.json").read_text())
        flat = {**d, **{k: v for x in d.values() if isinstance(x, dict) for k, v in x.items()}}
        return {k: (round(v, 1) if isinstance(v, float) else v) for k, v in flat.items() if k in ("state", "error") or k.endswith("_seconds")}

    def judge(name, words, commands, since, t0, times, whole=True):
        want = [f"DONE-{w}" for w in words]
        s.until(lambda: all(any(w in t.split() for t in told()) for w in want), 240, f"{name}: all are answered {[t[:40] for t in told()][-8:]}")
        first = round(time.time() - t0, 1)
        s.idle(room, 120)
        time.sleep(6)
        if whole and any("BUSY" in c for c in commands):  # moved aside because he wrote, a command goes on as a Watch and ends later
            s.until(lambda: all(f"ended-{c}\n" in busy.read_text() for c in commands if "BUSY" in c), 70, f"{name}: the command comes to its end")
            time.sleep(5)
            s.idle(room, 120)
        T = told()
        must([sum(w in t.split() for t in T) for w in want] == [1] * len(want), f"{name}: each is answered once {[sum(w in t.split() for t in T) for w in want]}")
        order = [next(i for i, t in enumerate(T) if w in t.split()) for w in want]
        must(order == sorted(order), f"{name}: in the order he wrote them {order}")
        held = next((c for c in reversed(tape.COUNTED) if words[-1] in c), {})
        must([held.get(w) for w in words] == [1] * len(words), f"{name}: each stands once in the memory {[held.get(w) for w in words]}")
        his = [r["text"] for r in s.page(room) if r["author"] == "user"]
        must(all(sum(f"CASE-{w} " in t for t in his) == 1 for w in words if "FIN" not in w), f"{name}: each of his stands once on the page")
        ran = busy.read_text() if busy.exists() else ""
        for c in commands:
            must(ran.count(f"begun-{c}\n") == 1, f"{name}: the command ran once ({ran.count(f'begun-{c}' + chr(10))})")
            if whole:
                must("WATCHED" in c or ran.count(f"ended-{c}\n") == 1, f"{name}: and to its end")
            else:  # `vibe stop` ends what runs, on every version
                print(f"      {name}: the command came to its end {ran.count(f'ended-{c}' + chr(10))} times", flush=True)
        must({r["state"] for r in s.rows("SELECT state FROM message_deliveries WHERE session_id=?", room)} == {"accepted"}, f"{name}: nothing is left waiting")
        table.append((name, *times, first))
        print(f"      {name}: back after {times[0]} s, no answer from the page for {times[1]} s, all told after {first} s | steps {steps(since)}", flush=True)

    def turn(name, kind, k, pace=0.02, alone=False):
        """A Turn of this kind is running, two more words of his wait."""
        since, first = len(tape.SEEN), f"W-{kind}{k}"
        tape.PACE[0] = pace
        s.say(room, f"CASE-{first} Do this one first, please.")
        s.until(lambda: any(x["case"] == first for x in tape.SEEN[since:]), 60, f"{name}: the Turn runs")
        time.sleep(3)
        if kind == "WATCHED":
            s.until(lambda: any(f"DONE-{first}" in t for t in told()), 60, f"{name}: it says that it began")
            s.idle(room)
            return since, [first], [first]
        if alone:  # with a word of his waiting a command is moved aside after a few seconds; without one it holds the Turn
            must(not any(f"DONE-{first}" in t for t in told()), f"{name}: it is still at it")
            return since, [first], [first] if "BUSY" in kind else []
        s.say(room, f"CASE-W-ONE{k} What is the first price?")
        s.say(room, f"CASE-W-TWO{k} And the second?")
        must(not any(f"DONE-{first}" in t for t in told()), f"{name}: it is still at it")
        return since, [first, f"W-ONE{k}", f"W-TWO{k}"], [first] if "BUSY" in kind else []

    if way in ("command", "button"):
        for k in range(1, 4):
            old, eye, had = main_pid(), Watcher(), (len(told()), len(tape.SEEN))
            eye.start()
            t0 = press(way)
            took = back(old, f"idle {k}", t0)
            eye.over = True
            time.sleep(4)
            must((len(told()), len(tape.SEEN)) == had, f"idle {k}: nobody is woken, nothing is told")
            table.append((f"idle {k}", took, eye.gap(), ""))
            print(f"      idle {k}: back after {took} s, no answer from the page for {eye.gap()} s | {job()}", flush=True)
        for k, (what, kind, pace) in enumerate((("a command of 30 s", "BUSY", 0.02), ("a command of 55 s", "BUSYL", 0.02), ("a command of 55 s, nobody else waits", "BUSYL", 0.02), ("an answer of 14 s", "LONGA", 0.1), ("an answer of a minute", "LONGA", 0.5), ("a command in a Watch", "WATCHED", 0.02), ("a second restart while the first one waits", "BUSY", 0.02)), 1):
            since, words, commands = turn(what, kind, k, pace, alone="nobody" in what)
            old, eye, all_old = main_pid(), Watcher(), service()
            eye.start()
            t0 = press(way)
            time.sleep(0.7)
            s.until(lambda: s.say(room, f"CASE-W-THREE{k} And this I write while it restarts.") or True, 60, f"{what}: his word is taken in")
            taken = round(time.time() - t0, 1)
            words.append(f"W-THREE{k}")
            if what.startswith("a second"):
                time.sleep(4)
                must(runs(old), f"{what}: the first one still waits for the work")
                try:
                    press(way)
                except (SystemExit, RuntimeError) as refused:  # said, not judged: what counts is that everything is done once
                    print("      the second one:", str(refused)[:300].replace("\n", " | "), flush=True)
            s.until(lambda: not runs(old), 170, f"{what}: the old service is gone")
            tape.PACE[0] = 0.02
            took = back(old, what, t0)
            eye.over = True
            if what.startswith("a second"):  # another one may still follow
                calm, was = time.time(), service()
                while time.time() - calm < 15:
                    time.sleep(0.5)
                    if service() != was:
                        calm, was = time.time(), service()
                s.ready()
            if kind == "WATCHED":
                words.append(f"W-FIN{k}")
            judge(what, words, commands, since, t0, (took, eye.gap()))
            left = all_old & service()
            must(not left, f"{what}: no process of before is left {[Path(f'/proc/{p}/cmdline').read_bytes().replace(bytes(1), b' ')[-160:] for p in left if runs(p)]}")
            print(f"      his word was taken in {taken} s after the press | {job()}", flush=True)
    elif way == "up":  # begun on the version before (HALFB_OLD), then the new one restarts it, for the first time: its engine is not there yet (#7189)
        def engine(seen):
            try:
                e = s.api("models/runtime/status")["runtime"]
                now = (s.api("version")["current"], (e.get("manifest") or {}).get("asset_release_tag"), (e.get("status") or {}).get("installed_version"), (e.get("status") or {}).get("health"))
            except (OSError, RuntimeError, ValueError, KeyError):
                now = ("nobody answers",)
            if not seen or seen[-1][1] != now:
                seen.append((round(time.time() - t0, 1), now))
        for k, (name, to, kind, pace) in enumerate((("the first time up", new_venv, "LONGA", 0.5), ("back", os.environ["HALFB_OLD"], "BUSYL", 0.02), ("up again", new_venv, "BUSY", 0.02), ("back, an answer", os.environ["HALFB_OLD"], "LONGA", 0.5), ("up again, an answer", new_venv, "LONGA", 0.5)), 1):
            since, words, commands = turn(name, kind, k, pace, alone=True)
            s.say(room, f"CASE-W-ONE{k} And one more thing.")
            words.append(f"W-ONE{k}")
            pid, seen = main_pid(), []
            t0 = time.time()
            s.venv = to
            print("      restart:", s.vibe("restart").strip().replace("\n", " | ")[:160], flush=True)
            while runs(pid) and time.time() < t0 + 120:
                engine(seen)
                time.sleep(0.3)
            tape.PACE[0] = 0.02
            while time.time() < t0 + 240 and not all(any(f"DONE-{w}" in t.split() for t in (told() if seen[-1][1] != ("nobody answers",) else [])) for w in words):
                engine(seen)
                time.sleep(0.4)
            took = round(time.time() - t0, 1)
            print(f"      {name}: both told after {took} s; the engine: {seen}", flush=True)
            s.ready()
            judge(name, words, commands, since, t0, (took, ""))
            engine(seen)
            print(f"      now {seen[-1][1]}", flush=True)
    elif way == "frozen":
        for k, by in enumerate(("command", "button"), 1):
            name = f"frozen, by the {by}"
            since, words, commands = turn(name, "BUSY", k)
            eye, pid = Watcher(), main_pid()
            os.kill(pid, signal.SIGSTOP)
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
            must(state.startswith("T"), f"{name}: the service {pid} stands still ({state})")
            eye.start()
            time.sleep(1)
            t0 = press(by)
            took = back(pid, name, t0)
            eye.over = True
            judge(name, words, commands, since, t0, (took, eye.gap()))
            print(f"      {job()}", flush=True)
    else:
        for k, (name, to) in enumerate((("back to rc1", os.environ["HALFB_OLD"]), ("up again", new_venv), ("back to rc1 once more", os.environ["HALFB_OLD"]), ("up again once more", new_venv)), 1):
            since, words, commands = turn(name, "BUSYL" if k % 2 else "BUSY", k)
            old = service()
            t0 = time.time()
            if k < 3:  # stopped, the other version started
                s.stop()
                s.until(lambda: not [p for p in old if Path(f"/proc/{p}").exists()], 60, f"{name}: nothing runs")
                s.venv = to
                s.vibe("start")
            else:  # restarted into the other version, by that one's own command
                s.venv = to
                print("      restart:", s.vibe("restart").strip().replace("\n", " | ")[:200], flush=True)
                s.until(lambda: not [p for p in old if Path(f"/proc/{p}").exists()], 120, f"{name}: the old processes are gone")
            s.until(lambda: s.api("version")["current"], 120, f"{name}: it answers")
            try:
                s.api("models/runtime/install", {})
            except RuntimeError:
                pass
            s.ready()
            took = round(time.time() - t0, 1)
            print(f"      now {s.api('version')['current']}", flush=True)
            judge(name, words, commands, since, t0, (took, ""), whole=k > 2)
    had = len(told()), len(tape.SEEN)
    s.again()
    time.sleep(20)
    must((len(told()), len(tape.SEEN)) == had, f"one more restart: nothing is told or asked again {had} {(len(told()), len(tape.SEEN))}")
    L = looks(s, room)
    seen = json.dumps([L["page"], L["activity"], L["details"], L["inbox"]], ensure_ascii=False)
    must(not SLIP.search(seen) and not [w for w in (*SECRET, "nobody reads the final message") if w in seen], "no slip, no line of the machinery and no raw error is shown")
    for word, words in tape.CUTS:
        print("CUT", word, words, flush=True)
    for row in table:
        print("TABLE", " | ".join(str(x) for x in row), flush=True)


def wakes(s):
    """List A 2d of 3.3.0rc4 (#7179): a Session hands out a Run and ends its Turn; the other one ends with a letter, or only says in its
    slip that it is done. How long until the first one is at it again: three times each, by the service's own clock."""
    from datetime import datetime
    for switch in ("+every", "+slip"):
        s.vibe("bot", "speaking", switch, "on")
    at = lambda t: datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()  # noqa: E731
    turns = lambda sid: s.rows("SELECT created_at, terminal_at, state FROM session_turns WHERE session_id=? ORDER BY created_at", sid)  # noqa: E731
    known = {r["id"] for r in s.rows("SELECT id FROM agent_sessions")}
    for how in ("letter", "slip"):
        took = []
        for k in range(1, 4):
            tag = f"{'L' if how == 'letter' else 'S'}{k}"
            one = s.new_chat(f"Asks {tag}")
            known.add(one)
            tape.SCRIPT[f"M-HAND{tag}"] = [("call", f"vibe agent run --agent vibey --title 'Count {tag}' --message 'CASE-M-PART{tag} TO={one} Count the hinges in the drawer and tell me.'"), ("text", '{"doing": {"hinges": "somebody counts them"}}')]
            tape.SCRIPT[f"M-PART{tag}"] = [("call", "sleep 6; echo 14"), *([("call", "vibe send @TO@ <<'MSG_END'\nThere are 14 hinges.\nMSG_END"), ("text", "{}")] if how == "letter" else [("text", '{"doing": {"count of the hinges": {"done": "14 hinges are in the drawer"}}}')])]
            s.say(one, f"CASE-M-HAND{tag} Have the hinges counted.")
            other = s.until(lambda: [r["id"] for r in s.rows("SELECT id FROM agent_sessions") if r["id"] not in known and turns(r["id"])], 90, f"{how} {k}: somebody new counts")[0]
            known.add(other)
            s.idle(one)
            s.until(lambda: turns(other)[0]["terminal_at"], 90, f"{how} {k}: the count has ended")
            s.until(lambda: len(turns(one)) > 1, 90, f"{how} {k}: who asked is at it again")
            s.idle(one)
            took.append(round(at(turns(one)[1]["created_at"]) - at(turns(other)[0]["terminal_at"]), 2))
            must(len(turns(one)) == 2 and len(turns(other)) == 1, f"{how} {k}: woken once, {took[-1]} s after the end of that Run")
        must(max(took) < 5, f"{how}: within seconds, not half a minute {took}")
        print("TABLE", f"from the end of a handed-out Run to the Session that asked, by its {how}", took, flush=True)
    time.sleep(35)
    must(all(len(turns(r["id"])) <= 2 for r in s.rows("SELECT id FROM agent_sessions")), "half a minute later nobody has been woken a second time")


def moved(s):
    """List B of 3.3.0rc7 (#7211): a bound home of rc1 with its three keys in plain sight; the new version takes over, the keys move into
    avault; then four answers, with one `vibe restart` in the middle of a Turn. Everything made up, no tunnel starts."""
    names = ("tunnel_token", "instance_secret", "session_secret")
    for switch in ("+every", "+slip"):
        s.vibe("bot", "speaking", switch, "on")
    room = s.api("bots", {"display_name": "Shop", "handle": "shop", "role": "Runs the shop", "model": tape.MODEL})["bot"]["session_id"]
    told = lambda: [r["text"] for r in s.page(room) if r["author"] != "user" and (r.get("text") or "").strip()]  # noqa: E731
    tape.THERE[0] = lambda word: any(word in t.split() for t in told())

    def written():
        cloud = json.loads((s.home / "config" / "config.json").read_text())["remote_access"]["vibe_cloud"]
        return {n: "PLAIN" if cloud.get(n) else "moved" if cloud.get(n + "_ref") and cloud.get(n + "_generation") else "NOTHING" for n in names}

    def main_pid():
        return int(json.loads((s.home / "runtime" / "status.json").read_text())["service_pid"] or 0)

    def ask(word, label):
        t0 = time.time()
        s.say(room, f"CASE-{word} What is it today?")
        s.until(lambda: any(f"DONE-{word}" in t.split() for t in told()), 120, f"{label}: {word} is answered")
        s.idle(room)
        must(sum(f"DONE-{word}" in t.split() for t in told()) == 1, f"{label}: {word} is answered once, after {time.time() - t0:.1f} s")

    must(set(written().values()) == {"PLAIN"}, f"on {s.version}: the three keys stand in plain sight {written()}")
    ask("W-ONE1", s.version)
    pid = main_pid()
    s.venv = VENV
    print("      restart:", s.vibe("restart").strip().replace("\n", " | ")[:160], flush=True)
    s.until(lambda: not Path(f"/proc/{pid}").exists() and main_pid() not in (0, pid), 120, "the old service is gone")
    s.until(lambda: s.api("version")["current"], 120, "it answers again")
    t0 = time.time()
    s.ready()
    now = s.api("version")["current"]
    s.until(lambda: set(written().values()) == {"moved"}, 900, f"{now}: the three keys have moved {written()}")
    print(f"      moved {time.time() - t0:.0f} s after it answered", flush=True)
    whole = "\n".join(p.read_text(errors="replace") for p in (s.home / "config").rglob("*") if p.is_file())
    must(not [v for v in ("made-up-tunnel-token", "instance-secret", "session-secret") if v in whole.replace('"instance_secret', "").replace('"session_secret', "")], f"{now}: no key stands in plain sight in the config folder")
    ask("W-ONE2", f"{now}, after the move")
    ask("W-ONE3", f"{now}, after the move")
    since = len(tape.SEEN)
    s.say(room, "CASE-W-BUSY4 Run the long one, then tell me.")
    s.until(lambda: any("W-BUSY4: the long" in x["step"] for x in tape.SEEN[since:]), 60, "the Turn runs")
    time.sleep(2)
    s.say(room, "CASE-W-TWO4 And this one waits.")
    pid, t0 = main_pid(), time.time()
    s.vibe("restart")
    s.until(lambda: not Path(f"/proc/{pid}").exists() and main_pid() not in (0, pid), 120, "the service is a new one")
    s.ready()
    s.until(lambda: all(any(w in t.split() for t in told()) for w in ("DONE-W-BUSY4", "DONE-W-TWO4")), 180, "both are answered")
    s.idle(room, 120)
    must([sum(w in t.split() for t in told()) for w in ("DONE-W-BUSY4", "DONE-W-TWO4")] == [1, 1], f"{now}, restarted after the move: both are answered once, after {time.time() - t0:.0f} s")
    must(set(written().values()) == {"moved"}, f"{now}, restarted: the keys are where they were {written()}")
    ask("W-ONE5", f"{now}, restarted after the move")
    must({r["state"] for r in s.rows("SELECT state FROM message_deliveries WHERE session_id=?", room)} == {"accepted"}, "nothing is left waiting")


def goodbye(s):
    """List of 3.3.0rc8, line 10 (gate deputy 47081; #7213, #7220). He says goodbye; the partner ends without a word, is told once that he
    has heard nothing, and gives its REASONS in words: they are nobody's to read. Beside it what must still reach him, and a slip copied
    from the prompt, which is nobody's matter. The control is rc7."""
    for switch in ("+every", "+slip"):
        s.vibe("bot", "speaking", switch, "on")
    room = s.api("bots", {"display_name": "Shop", "handle": "shop", "role": "Runs the shop", "model": tape.MODEL})["bot"]["session_id"]
    told = lambda: [r["text"] for r in s.page(room) if r["author"] != "user" and (r.get("text") or "").strip()]  # noqa: E731
    example = s.python("import json; from core.speaking_texts import CLOSING_SLIP as C; t = C.format(); i = t.index('{'); print(t[i:i + json.JSONDecoder().raw_decode(t[i:])[1]])").strip()
    must('"rc36"' in example and isinstance(json.loads(example), dict), f"the prompt's own example is read from the wheel {example[:70]!r}")
    look, none = ("call", "date +%F"), ("text", "{}")
    slip = '{"doing": {"awnings": "the third one is being sewn"}}'
    sends = "vibe send @TO@ <<'MSG_END'\nANSWER-{0} seven rolls are left.\nMSG_END"
    # name, what he writes, before the line, behind it, what he is to read
    cases = [
        ("BYE1", "Good night, see you tomorrow!", [look, none], [("text", "REASON-BYE1 The user only says good night and asks for nothing, so there is nothing to send.")], None),
        ("BYE2", "\u665a\u5b89\uff0c\u660e\u5929\u89c1\u3002", [none], [("text", "REASON-BYE2 \u7528\u6237\u53ea\u662f\u9053\u522b\uff0c\u4e0d\u9700\u8981\u56de\u590d\u3002")], None),
        ("BYE3", "Thanks, that was all. No need to reply.", [look, ("text", slip)], [("text", "REASON-BYE3 He asked for no reply.\n\n" + slip)], None),
        ("SENT4", "How many rolls are left?", [look, none], [("call", sends.format("SENT4")), none], "ANSWER-SENT4"),
        ("TEXT5", "And how many of the green ones?", [look, none], [("text", sends.format("TEXT5"))], "ANSWER-TEXT5"),
        ("WORDS6", "And of the white ones?", [look, ("text", "ANSWER-WORDS6 seven are left.")], [("text", "REASON-WORDS6 I have sent it.")], "ANSWER-WORDS6"),
    ]
    for name, his, before, after, wanted in cases:
        case, since, had = f"G-{name}", len(tape.SEEN), len(told())
        tape.SCRIPT[case] = dict(before=before, after=after)
        s.say(room, f"{his} CASE-{case}")
        s.until(lambda: any(f"{case} after the line" in x["step"] for x in tape.SEEN[since:]), 90, f"{name}: the line has come {steps(since)}")
        s.idle(room, 120)
        time.sleep(4)
        new = told()[had:]
        must(not [t for t in new if "REASON-" in t], f"{name}: nobody's reasons are shown {new}")
        must([t for t in new if wanted and wanted in t and "MSG_END" not in t and "vibe send" not in t] == new and len(new) == (1 if wanted else 0), f"{name}: he reads {'his answer, once, as its words' if wanted else 'nothing'} {new}")
    tape.SCRIPT["G-COPY7"] = dict(before=[("call", sends.format("COPY7")), ("text", example)], after=[none])
    s.say(room, "And how many brushes? CASE-G-COPY7")
    s.until(lambda: any("ANSWER-COPY7" in t for t in told()), 90, "COPY7: answered")
    s.idle(room, 120)
    time.sleep(3)
    who = s.vibe("who", "--all")
    must("rc36" not in who and "test machine" not in who and "dark cards" not in who, f"COPY7: the example of the prompt is nobody's matter {[x for x in who.splitlines() if 'rc36' in x or 'test machine' in x or 'dark cards' in x][:3]}")
    must("awnings" in who, "COPY7: what it really has in hand stands")
    had = told(), len(tape.SEEN)
    s.again()
    time.sleep(15)
    must((told(), len(tape.SEEN)) == had, "after a restart: nothing more is shown or asked")
    L = looks(s, room)
    seen = json.dumps([L["page"], L["activity"], L["inbox"]], ensure_ascii=False)
    must("REASON-" not in seen and "has been told nothing" not in seen, "no reason and no line of the machinery on the page, in the activity or the inbox")


def main():
    from kit import start
    WORK.mkdir(parents=True, exist_ok=True)
    if LANE in ("concise", "off"):
        import slackd
        slackd.redirect(VENV)
        slackd.serve()
    if LANE == "last":
        site = next(Path(VENV).glob("lib/python3*/site-packages"))
        (site / "halfb_slow.py").write_text(SLOW)
        (site / "halfb_slow.pth").write_text("import halfb_slow\n")
    if LANE == "tools" or os.environ.get("SQLLOG"):
        site = next(Path(VENV).glob("lib/python3*/site-packages"))
        (site / "halfb_sql.py").write_text(HOOK)
        (site / "halfb_sql.pth").write_text("import halfb_sql\n")
        os.environ["HALFB_SQL"] = str(WORK.resolve() / "sql")
    if LANE == "moved":
        os.environ["HALFB_BOUND"] = "1"
    s = start(os.environ["HALFB_OLD"] if LANE in ("up", "moved") else VENV, WORK, slack=LANE if LANE in ("concise", "off") else None)
    try:
        if LANE == "page":
            for case in ("TEXT-ZH", "TEXT-EN", "TWO-ZH", "TWO-EN", "SEAMS-EN", "LIST-ZH", "LIST-EN", "CODE", "INDENT", "SILENT-ZH", "SILENT-EN", "PAIR-ZH", "PAIR-EN", "LT-ZH", "LT-EN", "TOOL-ARGS", "TOOL-DONE"):
                one(s, case)
            between(s)
            stopped(s)
        elif LANE == "every":  # as on his Mac: every chat speaks with `vibe send`
            print("   ", s.vibe("bot", "speaking", "+every", "on").strip()[:200], flush=True)
            one(s, "SEND-ARGS")
            one(s, "SEND-DONE")
        elif LANE == "long":
            long(s)
        elif LANE == "slips":
            slips(s)
        elif LANE == "matter":
            matter(s)
        elif LANE == "last":
            last(s)
        elif LANE == "starts":
            starts(s)
        elif LANE == "waiting":
            waiting(s)
        elif LANE == "moved":
            moved(s)
        elif LANE == "goodbye":
            goodbye(s)
        elif LANE == "wakes":
            wakes(s)
        elif LANE in ("command", "button", "frozen", "rc1", "up"):
            restarts(s, LANE)
        elif LANE == "closed":
            closed(s)
        elif LANE == "tools":
            tools(s, os.environ["HALFB_SQL"])
        else:
            slack(s)
        logs = [line for path in (s.home / "logs").glob("vibe_*.log") for line in path.read_text(errors="replace").splitlines() if re.search(r"\bERROR\b|Traceback|IntegrityError", line)]
        print(f"    errors in the logs: {len(logs)} {[line[:260] for line in logs[:5]]}", flush=True)
        print(f"{s.version}, {LANE}: " + ("ALL OK" if not bad else f"{len(bad)} BAD"), flush=True)
    finally:
        tape.GO.set()
        s.stop()
        (WORK / "out.json").write_text(json.dumps(dict(seen=tape.SEEN, out=out), ensure_ascii=False, indent=1, default=str))
    return 1 if bad else 0


try:
    code = main()
except SystemExit as stop:
    print(f"BAD {str(stop)[:6000]}", flush=True)
    code = 1
raise SystemExit(code)
