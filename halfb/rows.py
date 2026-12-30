"""Half B of avibe-bot/avibe#6972: a GPT answer that was cut goes on, on the installed service. What stands in the rows, on the page's
own reading, in the inbox, in Activity and in the outbox.

    python rows.py page|every|closed|concise|off|tools WORKDIR VENV
"""
import json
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


def main():
    from kit import start
    import os
    WORK.mkdir(parents=True, exist_ok=True)
    if LANE in ("concise", "off"):
        import slackd
        slackd.redirect(VENV)
        slackd.serve()
    if LANE == "tools":
        site = next(Path(VENV).glob("lib/python3*/site-packages"))
        (site / "halfb_sql.py").write_text(HOOK)
        (site / "halfb_sql.pth").write_text("import halfb_sql\n")
        os.environ["HALFB_SQL"] = str(WORK.resolve() / "sql")
    s = start(VENV, WORK, slack=LANE if LANE in ("concise", "off") else None)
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
