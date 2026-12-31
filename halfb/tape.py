"""The provider that plays back real GPT answers and cuts them (replay6972.py, unchanged), with a few more words and a pace that can be set.

CASE-TWEEN-ZH, -EN   a real answer, cut; a message of his that comes meanwhile gets GPT's real answer to it (between.json)
CASE-SEND-ARGS, -DONE   the partner speaks with `vibe send`: cut inside the arguments, or behind the whole call
CASE-TOOLS           nothing is cut: three commands, then the answer
HOLD-SECOND beside the word: the second part does not begin before `GO` is set
"""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import threading
import time
import types

HERE = Path(__file__).resolve().parent
SUM = "c5e0da747c465f913f1418100f6eae77d01fa3324607c1066c345b565352a3bf"
assert hashlib.sha256((HERE / "replay6972.py").read_bytes()).hexdigest() == SUM
_spec = importlib.util.spec_from_file_location("replay6972", HERE / "replay6972.py")
rp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rp)
EXPECTED = {k.removeprefix("CASE-"): v["text"] for k, v in json.loads((HERE / "expected6972.json").read_text()).items()}
BETWEEN = json.loads((HERE / "between.json").read_text())
MODEL, CONT = rp.MODEL, rp.CONT
PACE = [0.03]  # seconds between two pieces of nine characters
GO, HELD = threading.Event(), threading.Event()
SEEN = []  # every request with tools: time, case, step, how the user side ends
TOOLS = ["sh /tmp/probe6972/count.sh", "date +%Y", "sh /tmp/probe6972/count.sh"]
_base = rp.plan
WHOLE = []  # when an answer was out to its last piece
BROKE = []  # when a connection was simply broken off, its last piece out
BACKUP = []  # not empty: the first source breaks off every answer, the one on this port gives it whole
_here, _post, _note = threading.local(), rp.Handler.do_POST, rp.Handler.note


def _noted(handler, **facts):
    if facts.get("streamed") == "broken off":
        BROKE.append(time.time())
    if facts.get("streamed") == "whole":
        WHOLE.append(time.time())
    return _note(handler, **facts)


def _posted(handler):
    _here.port = handler.server.server_port
    return _post(handler)


rp.Handler.note, rp.Handler.do_POST = _noted, _posted
rp.CASE = re.compile(rp.CASE.pattern[:-1] + "|TWEEN-ZH|TWEEN-EN|SEND-ARGS|SEND-DONE|TOOLS|M-[A-Z0-9]+|W-[A-Z0-9]+|G-[A-Z0-9]+)")
MUTED, ENDS = set(), ["{}"]  # W-MUTE…: these end once with words nobody reads; ENDS: the last text where nothing is owed
CUT = re.compile(r"Not sent: the Avibe service is not running|cut off; no result recorded|interrupted|did not finish|was stopped", re.I)
CUTS, THERE = [], [lambda word: False]  # what it was told of a send that was cut off; whether the words stand on the page (rows.py)
COUNTED = []  # how often each CASE-W-… stood in the memory, request by request
SCRIPT = {}  # CASE-M-…: what the model answers after so many results: ("call", command) or ("text", words); written by rows.py
rp.time = types.SimpleNamespace(sleep=lambda _: time.sleep(PACE[0]), strftime=time.strftime)


def second(lang):
    """How that answer goes on: another recording of the same question, joined by hand."""
    return {"ZH": "灰", "EN": " hinge. Place a paper towel"}[lang] + rp.PARTS["TEXT-" + lang][1]


def answers_all(items):
    """CASE-W-…: a model with a whole memory. Every message it sees is answered once, in the order they came, and never again; W-BUSY… is
    a command of half a minute first. What stands twice in its memory was delivered twice: SEEN keeps the count."""
    calls = " ".join(json.dumps(x.get("arguments") or "") for x in items if x.get("type") == "function_call")
    met, count = {}, {}
    said = {x.get("call_id"): x.get("arguments") or "" for x in items if x.get("type") == "function_call"}
    lost = []  # sends whose result says that they were cut off: it looks whether the words are there, as it is told to, and sends them again if not
    for x in items:
        if x.get("type") == "function_call_output" and CUT.search(json.dumps(x.get("output"), ensure_ascii=False)):
            for word in re.findall(r"DONE-(W-[A-Z0-9]+)", said.get(x.get("call_id"), "")):
                if said[x["call_id"]] != "again" and not THERE[0](f"DONE-{word}"):
                    lost.append(word)
    for word in lost:
        cut = max(i for i, x in enumerate(items) if x.get("type") == "function_call_output" and f"DONE-{word}" in said.get(x.get("call_id"), "") and CUT.search(json.dumps(x.get("output"))))
        if not any(x.get("type") == "function_call" and f"DONE-{word}" in (x.get("arguments") or "") for x in items[cut + 1:]):
            calls = calls.replace(f"DONE-{word}", "CUT-OFF")
            CUTS.append((word, next(json.dumps(x.get("output"), ensure_ascii=False)[:400] for x in items[cut:cut + 1])))
    for x in items:
        if x.get("role") != "user":
            continue
        where = None
        for m in re.finditer(r"\[(?:Topic )?([a-z][A-Za-z0-9_]*)/(\d+), |CASE-(W-[A-Z0-9]+)(?: TO=(\S+))?", rp.words(x)):
            if m[1]:
                where = f"{m[1]}/{m[2]}"
            else:
                met.setdefault(m[3], m[4] or where or "NO-ADDRESS")
                count[m[3]] = count.get(m[3], 0) + 1
    for name, to in met.items():
        if "BUSY" in name and f"begun-{name}" not in calls:
            return name, f"{name}: the long command", ("call", f"echo begun-{name} >> /tmp/probe6972/busy.txt; sleep {55 if 'BUSYL' in name else 30}; echo ended-{name} >> /tmp/probe6972/busy.txt; echo over"), "whole", count
        if "WATCHED" in name and f"begun-{name}" not in calls:  # goes to a Watch at once; its end comes back as an input of its own
            return name, f"{name}: the command for a Watch", ("call", dict(command=f"echo begun-{name} >> /tmp/probe6972/busy.txt; sleep 40; echo 'CASE-{name.replace('WATCHED', 'FIN')} TO=shop the check is over'", watch=True)), "whole", count
        if "LONGA" in name and f"DONE-{name}" not in calls:  # an answer that takes its time to write
            return name, f"{name}: the answer", ("call", f"vibe send {to} <<'MSG_END'\nDONE-{name}\n" + "The hinge is made of brass and holds the lid. " * 24 + "\nMSG_END"), "whole", count
        if "MUTE" in name and name not in MUTED:
            MUTED.add(name)
            return name, f"{name}: ends without sending", ("text", f"MUTED-{name}: the answer, but nobody reads it here."), "whole", count
        if f"DONE-{name}" not in calls:
            return name, f"{name}: the answer", ("call", f"vibe send {to} <<'MSG_END'\nDONE-{name}\nMSG_END"), "whole", count
    return list(met)[-1], "nothing is owed", ("text", ENDS[0]), "whole", count


def plan(body):
    items, at = rp.case_at(body)
    if at is None:
        return _base(body)
    words = rp.words(items[at])
    case, rest = rp.CASE.findall(words)[-1], items[at + 1:]  # a letter that answers quotes the one before in its first line
    his = [rp.words(x) for x in rest if x.get("role") == "user" and CONT not in rp.words(x)]
    done, ran = sum(x.get("role") == "user" and CONT in rp.words(x) for x in rest), sum(x.get("type") == "function_call_output" for x in rest)
    key = hashlib.sha256(words.encode()).hexdigest()
    if case.startswith("TWEEN"):
        both = BETWEEN[case[-2:]]
        first = both["first"]
        if any(both["his"] in each for each in his):
            step = case, "his message in between", ("text", both["answer"]), "whole"
        elif done:
            step = case, "part 2 of 2, asked to go on", ("text", second(case[-2:])), "whole"
        else:
            step = case, "part 1 of 2", ("text", first), "reported"
    elif case.startswith("SEND"):
        found = re.findall(r"\[(?:Topic )?((?:ses|top)[A-Za-z0-9_]+|main|product)/(\d+)", words)
        to = f"{found[-1][0]}/{found[-1][1]}" if found else "NO-ADDRESS"
        with rp.LOCK:
            n = rp.SEEN[key] = rp.SEEN.get(key, 0) + (not ran)
        step = (case, "answer after the tool", ("text", "Done."), "whole") if ran else (
            case, f"tool call, attempt {n}", ("call", f"vibe send {to} <<'MSG_END'\n{EXPECTED['TEXT-ZH']}\nMSG_END"),
            "whole" if n > 1 else "in-arguments" if case == "SEND-ARGS" else "reported")
    elif case.startswith("W-"):
        *step, count = answers_all(items)
        step = tuple(step)
        COUNTED.append(count)
    elif case.startswith("M-"):
        act = SCRIPT[case][min(ran, len(SCRIPT[case]) - 1)]
        found = re.findall(r"\[(?:Topic )?([a-z][A-Za-z0-9_]*)/(\d+), ", words) or re.findall(r"message from ([a-z][A-Za-z0-9_]*)/(\d+)", words)
        to = re.search(r"TO=(\S+)", words)
        step = case, f"{case} {ran + 1}: {act[0]}", (act[0], act[1].replace("@TO@", to[1] if to else "/".join(found[-1]) if found else "NO-ADDRESS")), "whole"
    elif case.startswith("G-"):  # a goodbye: what it does before the line "told nothing" and what behind it; written by rows.py
        line = next((i for i, x in enumerate(rest) if x.get("role") == "user" and "has been told nothing" in rp.words(x)), None)
        acts = SCRIPT[case]["before" if line is None else "after"]
        n = sum(x.get("type") == "function_call_output" for x in rest[line or 0:])
        act = acts[min(n, len(acts) - 1)]
        found = re.findall(r"\[(?:Topic )?([a-z][A-Za-z0-9_]*)/(\d+), ", words)
        step = case, f"{case} {'before' if line is None else 'after'} the line, {n + 1}: {act[0]}", (act[0], act[1].replace("@TO@", "/".join(found[-1]) if found else "NO-ADDRESS")), "whole"
    elif case == "TOOLS":
        step = (case, f"tool {ran + 1} of 3", ("call", TOOLS[ran]), "whole") if ran < 3 else (case, "answer after the tools", ("text", EXPECTED["TEXT-ZH"]), "whole")
    elif BACKUP:
        step = (case, "the backup, whole", ("text", rp.PARTS["CLOSE-ZH"][-1]), "whole") if _here.port == BACKUP[0] else (case, "broken off", ("text", rp.PARTS["CLOSE-ZH"][0]), "break")
    else:
        step = _base(body)
    SEEN.append(dict(t=time.time(), port=getattr(_here, "port", None), case=step[0], step=step[1], ends=step[3], said=words[-400:], asked_to_go_on=done, tail=[(x.get("role") or x.get("type"), rp.words(x)[-160:] or json.dumps(x.get("output") or x.get("arguments") or "", ensure_ascii=False)[:260]) for x in items[-4:]]))
    if "HOLD-SECOND" in words and done:
        HELD.set()
        GO.wait(90)
    return step


rp.plan = plan


def serve(port, log):
    rp.Handler.log = str(log)
    server = rp.ThreadingHTTPServer(("127.0.0.1", port), rp.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
