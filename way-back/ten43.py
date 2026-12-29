"""Ten quick messages from the page to one partner, and a partner's first request: the installed service, a stand-in provider that writes down every request.

    python ten43.py WORKDIR OUT VENV          one version in a fresh home, everything made up
    python ten43.py compare OLD_OUT NEW_OUT   the first request of a partner, old beside new, on three protocols

HIS ORDER is the order in which the page sent them. A word is READ when it stands in a request; it counts once if the last request of the Turn holds it once.
"""
from pathlib import Path
import difflib
import json
import re
import sys

LANES = [("claude", "claude-opus-5-6", "anthropic", ""), ("gpt", "gpt-6.3-astra", "openai_responses", "/openai/v1"), ("gemini", "gemini-4-neon", "google", "/v1beta")]


def system_of(b):
    if b.get("contents") is not None:
        return "\n".join(p.get("text") or "" for p in (b.get("systemInstruction") or b.get("system_instruction") or {}).get("parts") or [])
    s = b.get("system") or b.get("instructions") or ""
    if not s and isinstance(b.get("input"), list):
        s = "\n".join(flat_(x.get("content")) for x in b["input"] if x.get("role") in ("system", "developer"))
    return s if isinstance(s, str) else "\n".join(x.get("text") or "" for x in s)


def flat_(c):
    return c if isinstance(c, str) else "\n".join(x.get("text") or "" for x in c or [] if isinstance(x, dict) and isinstance(x.get("text"), str))


def heard(b):
    """Every text of the user side in one request, in the order the model reads it."""
    if b.get("contents") is not None:
        return [p["text"] for x in b["contents"] if x.get("role") == "user" for p in x.get("parts") or [] if p.get("text")]
    return [flat_(x.get("content")) for x in b.get("messages") or b.get("input") or [] if isinstance(x, dict) and x.get("role") == "user" and flat_(x.get("content")).strip()]


def plain(t):
    names = {}
    t = re.sub(r"\b(?:ses|trn_|msg_|toolu_|proj_|agt_|dlv_|top|call_)(?!_main\b)[a-z0-9_-]{8,}\b|\b[0-9a-f]{12}\b|\b[0-9a-f]{32}\b|\b[0-9a-f]{64}\b|\b[0-9a-f]{8}-[0-9a-f-]{27}\b", lambda f: names.setdefault(f[0], f"<id{len(names)}>"), t)
    t = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z| ?UTC[+-]\d\d:\d\d|[+-]\d\d:\d\d)?", "TIME", t)
    t = re.sub(r"work-(?:old|new)\b", "WORK", t)
    return re.sub(r"\bos: Linux [\w.-]+ ", "os: Linux KERNEL ", t)


if sys.argv[1] == "compare":
    a, b = (json.loads(Path(p).read_text()) for p in sys.argv[2:4])
    print(f"first request of a partner: {a['version']} beside {b['version']}")
    for lane, *_ in LANES:
        x, y = (json.loads(plain(json.dumps(side["first"][lane], ensure_ascii=False))) for side in (a, b))
        print(f"== {lane}: fields " + ("the same" if sorted(x) == sorted(y) else f"{sorted(x)} {sorted(y)}"))
        for k in sorted({*x, *y}):
            print(f"   {k}: " + ("same" if x.get(k) == y.get(k) else "DIFFERS") + f", {len(json.dumps(x.get(k), ensure_ascii=False))} and {len(json.dumps(y.get(k), ensure_ascii=False))} characters")
            if x.get(k) != y.get(k):
                for line in list(difflib.unified_diff(json.dumps(x.get(k), ensure_ascii=False, indent=1).replace("\\n", "\n").split("\n"), json.dumps(y.get(k), ensure_ascii=False, indent=1).replace("\\n", "\n").split("\n"), lineterm="", n=0))[2:60]:
                    print("      " + line[:420])
    raise SystemExit(0)

import os  # noqa: E402
import secrets  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

OUT, VENV = Path(sys.argv[2]), sys.argv[3]
sys.argv = [sys.argv[0], VENV, VENV, sys.argv[1]]
sys.path.insert(0, str(Path(__file__).parent))
import stand  # noqa: E402
import talk  # noqa: E402
from talk import HOME, WORK, env, page, rows, until, up  # noqa: E402

api = talk.api
bad = []


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


def plan(b):
    """New words of his: a moment of work, then one line to him by the command. Nothing new: the closing slip. A long job where he asks for one."""
    if not stand.tools_of(b):
        return "A title"
    words, done = stand.last(b)
    if done:
        return "{}"
    found = re.findall(r"\[Topic (\S+?)/(\d+)", words)
    if not found:
        return "{}"
    pause = 12 if "LONG JOB" in words else 0 if INSTANT else 1.2
    return stand.shell(b, f"sleep {pause}; vibe send {found[-1][0]}/{found[-1][1]} <<'MSG_END'\nHeard up to {found[-1][1]}.\nMSG_END")


stand.plan = plan
INSTANT = []  # not empty: it answers as fast as it can


def rests(chat="ses_main"):
    s = api(f"sessions/{chat}/turn-state")
    return s["foreground"] == "idle" and not s["in_flight"] and not s["pending_input_count"]


def idle(seconds=180):
    until(rests, seconds, "the partner is idle")
    time.sleep(2)
    until(rests, seconds, "the partner is idle")


def post(room, words):
    """One press of Enter: its own connection, as a page that does not wait for the answer to the message before."""
    web = talk.Web()
    t = time.monotonic()
    web(f"sessions/{room}/messages", {"text": words, "metadata": {"client_message_id": secrets.token_hex(8)}})
    return round(time.monotonic() - t, 2)


def ten(name, lane, gaps, rooms, together, before=None):
    """before: words that set it to work first. gaps: seconds between two presses. together: not waiting for the answer to the last press."""
    idle()
    begun, mark = len(stand.SEEN), secrets.token_hex(2)
    if before:
        post("ses_main", f"LONG JOB {mark}, please look at everything.")
        until(lambda: any(f"LONG JOB {mark}" in " ".join(heard(x["body"])) for x in stand.SEEN[begun:]), 60, "it works")
        time.sleep(1)
    stress = together and max(gaps) < .2
    want, sent, threads = [f"word {mark}-{i:02}." for i in range(1, 11)], [], []
    began = time.monotonic()
    for i, words in enumerate(want):
        room = rooms[i % len(rooms)]
        if together:
            th = threading.Thread(target=lambda r=room, w=words: sent.append((w, post(r, w))))
            th.start()
            threads.append(th)
        else:
            sent.append((words, post(room, words)))
        time.sleep(gaps[i % len(gaps)])
    for th in threads:
        th.join(60)
    took = round(time.monotonic() - began, 1)
    idle()
    mine = [x for x in stand.SEEN[begun:] if stand.tools_of(x["body"]) and any(mark in t for t in heard(x["body"]))]
    joined = ["\n".join(heard(x["body"])) for x in mine]
    end = joined[-1] if joined else ""
    times = [end.count(w) for w in want]
    read = re.findall(rf"word {mark}-(\d\d)\.", end)
    numbers = dict(rows("SELECT m.content_text, a.number FROM messages m JOIN agent_messages a ON a.room_message_id = m.id WHERE m.content_text LIKE ?", f"word {mark}-%"))
    his_rows = list(dict.fromkeys([w[-3:-1] for w, in rows("SELECT content_text FROM messages WHERE content_text LIKE ? AND type='user' ORDER BY created_at, rowid", f"word {mark}-%")]))  # a topic's word stands in the topic and in the partner's memory
    by_number = [w[-3:-1] for w in sorted((w for w in want if w in numbers), key=lambda w: int(numbers[w]))]
    his = [w[-3:-1] for w in want]
    step = [sum(w in t for w in want) for t in joined]  # how many of the ten each request holds: what joined while it worked
    left = [row for row in rows("SELECT state, count(*) FROM message_deliveries WHERE session_id='ses_main' AND state NOT IN ('accepted', 'withdrawn') GROUP BY state")] + [q for room in sorted({*rooms}) if (q := api(f"sessions/{room}/queue")["queued"])]
    r = dict(round=name, lane=lane, took=took, slowest_post=max(s for _, s in sent), his=his, by_number=by_number, read=read, times=times, holds=step, left=left, page=his_rows, stress=stress, requests=len(mine))
    must(times == [1] * 10, f"{name}, {lane}: each of the ten is read once {times if times != [1] * 10 else ''}")
    must(read == by_number, f"{name}, {lane}: in the order in which the service numbered them {(read, by_number) if read != by_number else ''}")
    if stress:  # faster than a hand: two requests are under way at once, and the service sees them as they come in
        print(f"{'note' if read != his else 'ok  '} {name}, {lane}: in his order {read if read != his else ''}", flush=True)
    else:
        must(read == his, f"{name}, {lane}: in his order {read if read != his else ''}")
    print(f"{'ok  ' if his_rows == his else 'note'} {name}, {lane}: so they stand on the page {his_rows if his_rows != his else ''}", flush=True)
    above = []
    for room in {*rooms}:  # as the page reads it: the newest rows of the room, in the order in which it draws them
        drawn = api(f"sessions/{room}/messages?limit=100&tail=1")["messages"]
        at = {int(row["number"]): i for i, row in enumerate(drawn) if row.get("number") and row["author"] == "user"}
        for i, row in enumerate(drawn):
            if row["author"] == "agent" and (n := re.search(r"Heard up to (\d+)\.", row["text"] or "")) and at.get(int(n[1]), -1) > i:
                above.append((room, row["text"], n[1]))
        r_seen = sum(1 for row in drawn if row["author"] == "agent" and "Heard up to" in (row["text"] or ""))
        must(r_seen > 0 or len({*rooms}) > 1, f"{name}, {lane}: answers stand on the page ({r_seen})")
    r["above"] = above
    must(not above, f"{name}, {lane}: no answer stands above the message it answers {above if above else ''}")
    must(not left, f"{name}, {lane}: nothing is left waiting {str(left)[:300] if left else ''}")
    # what it was given earlier stands unmoved in every later request
    grew = all(b[: len(a)] == a for a, b in zip([re.findall(rf"word {mark}-\d\d\.", t) for t in joined], [re.findall(rf"word {mark}-\d\d\.", t) for t in joined][1:]))
    must(grew, f"{name}, {lane}: no later request puts them in another order")
    print(f"      ten in {took} s, the slowest press {r['slowest_post']} s; {len(mine)} requests, which held {step} of the ten", flush=True)
    return r


def main():
    for folder in (WORK / "home", HOME, WORK / "shop"):
        folder.mkdir(parents=True)
    _, stand.URL = stand.serve()
    subprocess.run([f"{VENV}/bin/python", "-c", talk.SEED], env=env(VENV), cwd=WORK, check=True, timeout=60)
    up(VENV, "the service")
    version = api("version")["current"]

    def engine():
        try:
            api("models/runtime/install", {})
        except RuntimeError:
            pass
        return api("models/runtime/status")["runtime"]["status"].get("health") == "ok"
    until(engine, 240, "the engine is there")
    for lane, model, protocol, base in LANES:
        source = api("models/sources", dict(kind="api_key", vendor="custom", protocol=protocol, display_name="Stand-in " + lane, base_url=stand.URL + base, key="stand-in-" + "x" * 24))["source"]
        have = api("models/agents/vibey/models")["agent"].get("catalog_models") or []
        if model not in {each.get("id") for each in have}:
            api("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": model, "origin": "manual"}]}, "PUT")
        api(f"models/agents/vibey/chain?model={model}", {"hops": [{"source_id": source["id"], "model_id": model}]}, "PUT")
    api("sessions/main")
    print("   ", subprocess.run([f"{VENV}/bin/vibe", "bot", "speaking", "+every", "on"], env=env(VENV), cwd=WORK, capture_output=True, text=True, timeout=60).stdout.strip()[:200], flush=True)  # as on his Mac
    out = dict(version=version, first={}, rounds=[])
    topic = None
    for lane, model, *_ in LANES:
        api("sessions/ses_main", {"model": model}, "PATCH")
        begun = len(stand.SEEN)
        post("ses_main", f"Good morning, {lane}. What is on today?")
        until(lambda: any(stand.tools_of(x["body"]) for x in stand.SEEN[begun:]), 90, "its first request")
        idle()
        out["first"][lane] = next(x["body"] for x in stand.SEEN[begun:] if stand.tools_of(x["body"]))
    for lane, model, *_ in LANES:
        api("sessions/ses_main", {"model": model}, "PATCH")
        topic = topic or api("sessions", {"partner": "main", "project_id": None})["id"]
        R = out["rounds"]
        R.append(ten("one after another, idle before", lane, [0], ["ses_main"], False))
        R.append(ten("quick, idle before", lane, [.07], ["ses_main"], True))
        R.append(ten("as fast as a hand, idle before", lane, [.45, .3, .6], ["ses_main"], True))
        INSTANT.append(1)
        R.append(ten("as fast as a hand, answered at once", lane, [.45, .3, .6], ["ses_main"], True))
        R.append(ten("one by one, answered at once", lane, [.9], ["ses_main"], False))
        INSTANT.clear()
        R.append(ten("quick, while it works", lane, [.07], ["ses_main"], True, before=True))
        R.append(ten("spread over its work", lane, [.4, 1.5, .1, .1, 2.2], ["ses_main"], True, before=True))
        R.append(ten("main chat and a topic in turns, while it works", lane, [.3], ["ses_main", topic], True, before=True))
        OUT.write_text(json.dumps(out, ensure_ascii=False))
    out["seen"] = [dict(t=x["t"], path=x["path"], heard=heard(x["body"])[-6:], answer=x["answer"]) for x in stand.SEEN]
    OUT.write_text(json.dumps(out, ensure_ascii=False))
    logs = [line for path in (HOME / "logs").glob("vibe_*.log") for line in path.read_text(errors="replace").splitlines() if re.search(r"\bERROR\b|Traceback|IntegrityError", line)]
    print(f"    errors in the logs: {len(logs)} {[line[:240] for line in logs[:4]]}", flush=True)
    print(f"{version}: " + ("ALL OK" if not bad else f"{len(bad)} BAD"), flush=True)
    return 1 if bad else 0


try:
    code = main()
except SystemExit as stop:
    print(f"BAD {str(stop)[:6000]}", flush=True)
    code = 1
finally:
    stand.GO.set()
    subprocess.run([f"{VENV}/bin/vibe", "stop"], env=env(VENV), capture_output=True, timeout=120)
raise SystemExit(code)
