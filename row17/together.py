"""Row for 3.3.1rc9: Claude Code, Codex, OpenCode and Vibey, five chats each, and a provider that refuses all twenty in the same moment.
together.py WORK VENV named|plain. named: it says when its quota returns (150 s); plain: it says nothing. Real clock, real engine, real programs."""
import collections
import gzip
import io
import json
import re
import sys
import threading
import time
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
WORK, VENV, HOW = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]
sys.argv[3] = "1"
exec(Path("row17/long_wait.py").read_text().split("\nserver = ")[0].replace('"input_tokens": 9', '"input_tokens": 9000'))  # the provider that says a word back, must(), kit
CHATS, BACK = 5, 150
gate, active = threading.Condition(), []
refusing, began, held, refused, packed = False, None, {"claude": set(), "gpt": set()}, [], collections.Counter()


MARK = re.compile(r"WORD-(CODEX[A-Z])([0-9])")


class Refuses(Provider):  # noqa: F821
    def do_POST(self):
        global began
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        packed[self.headers.get("Content-Encoding") or "plain"] += 1
        if self.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
            self.headers.replace_header("Content-Length", str(len(raw)))
        text = raw.decode(errors="replace")
        if "WORD-CODEX" in text:  # What stands in the active user role: behind the last thing anybody else said.
            items = json.loads(text).get("input") or []
            behind = max([n for n, each in enumerate(items) if each.get("role") == "assistant" or str(each.get("type")).endswith(("_call", "_output", "reasoning"))] or [-1])
            texts = [part.get("text") or "" for each in items[behind + 1:] if each.get("role") == "user"
                     for part in ([{"text": each["content"]}] if isinstance(each.get("content"), str) else each.get("content") or [])]
            # As they stand, each time they stand there, and whose marks are anywhere in the request.
            active.append((time.time(), [mark for each in texts for mark in MARK.findall(each)], sorted({who for who, _n in MARK.findall(text)})))
        side = "claude" if self.path.split("?")[0].endswith("/messages") else "gpt"
        if not refusing or "count_tokens" in self.path:
            line, self.rfile = self.rfile, io.BytesIO(raw)
            try:
                return super().do_POST()
            finally:
                self.rfile = line
        asked = re.findall(r"WORD-([A-Z]+[0-9])", text)
        with gate:
            if began is None:  # Everybody's request stands here until all have come: then they are refused together.
                held[side] |= {name for name in asked[-1:] if name.endswith("2")}
                gate.notify_all()
                gate.wait_for(lambda: began is not None, 45)
                if began is None:
                    began = time.time()
                    gate.notify_all()
            refused.append((time.time() - began, side, asked[-1] if asked else "-"))
        left = max(1, round(BACK - (time.time() - began)))
        if side == "claude":
            error = {"type": "error", "error": {"type": "rate_limit_error", "message": "This request would exceed your account's rate limit."}}
        else:
            error = {"error": {"type": "usage_limit_reached", "message": "The usage limit has been reached", **({"resets_in_seconds": left} if HOW == "named" else {})}}
        data = json.dumps(error).encode()
        self.send_response(429)
        if HOW == "named":
            self.send_header("Retry-After", str(left))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


server = ThreadingHTTPServer(("127.0.0.1", PORT), Refuses)  # noqa: F821
threading.Thread(target=server.serve_forever, daemon=True).start()
s = kit.Service(VENV, WORK)  # noqa: F821
for folder in (WORK / "home", s.home, kit.PROBE):  # noqa: F821
    folder.mkdir(parents=True, exist_ok=True)
s.python(kit.SEED.replace("c.save(", "c.agents.claude.enabled = c.agents.codex.enabled = c.agents.opencode.enabled = True\nc.save(", 1))  # noqa: F821
s.vibe("start")
print("==", s.until(lambda: s.api("version")["current"], 120, "the service answers"), HOW, flush=True)
s.until(lambda: {"vibey", "claude", "codex", "opencode"} <= {each["backend"] for each in s.api("agents")["agents"]}, 90, "the four programs are there")
sources = {}
for protocol, url in (("anthropic", f"http://127.0.0.1:{PORT}"), ("openai_responses", f"http://127.0.0.1:{PORT}/v1")):  # noqa: F821
    sources[protocol] = s.until(lambda: s.api("models/sources", dict(kind="api_key", vendor="custom", protocol=protocol, display_name=protocol, base_url=url, key=f"inert-6972-{protocol}"))["source"]["id"], 240, f"the {protocol} provider is taken")
def explained(*asked):  # Whoever is refused while he sets it up, with the log of that moment.
    try:
        return plain_api(*asked)
    except RuntimeError as error:
        if "503" in str(error) and HOW == "setup":
            print("REFUSED", str(error)[:300], flush=True)
            print("\n".join("   L " + line[:420] for line in s.tail(70).splitlines()), flush=True)
            sys.exit(1)
        if "503" in str(error) and "engine_down" in str(error):  # Not what this row asks. Counted, and pressed again.
            turned_away.append(asked[0])
            print("    turned away while it is set up:", str(error)[:200], flush=True)
            if len(turned_away) < 12:
                time.sleep(3)
                return explained(*asked)
        raise


plain_api, s.api, turned_away = s.api, explained, []
chats = {}
if HOW == "codex":  # Only this: several brand-new Codex chats in the same moment.
    MODELS = {"codex": MODELS["codex"]}  # noqa: F821
for backend, model in MODELS.items():  # noqa: F821
    agent = next(each["name"] for each in s.api("agents")["agents"] if each["backend"] == backend)
    if backend != "vibey":
        s.api(f"models/agents/{backend}/mode", {"mode": "hub"}, "PATCH")
    have = s.api(f"models/agents/{backend}/models")["agent"].get("catalog_models") or []
    if model not in {each.get("id") for each in have}:
        s.api(f"models/agents/{backend}/models", {"baseline": have, "models": [*have, {"id": model, "origin": "manual", **({"native_protocol": "openai_responses"} if backend == "opencode" else {})}]}, "PUT")
    s.api(f"models/agents/{backend}/chain?model={model}", {"hops": [{"source_id": sources["anthropic" if backend == "claude" else "openai_responses"], "model_id": model}]}, "PUT")
    for n in range(CHATS):
        chats[f"{backend.upper()}{chr(65 + n)}"] = s.api("sessions", {"project_id": None, "agent_name": agent, "model": model, "title": f"{backend} {n}"})["id"]


if HOW == "setup":
    print("RESULT set up without a refusal", flush=True)
    s.stop()
    sys.exit(0)


def rows(name):
    try:
        return [(r["author"], r.get("type"), (r.get("text") or "")[:400]) for r in s.page(chats[name])]
    except (OSError, RuntimeError, ValueError, KeyError):
        return []


def answers(name, word):
    return sum(author != "user" and word in text for author, _kind, text in rows(name))


def everybody(number, seconds):
    until = time.time() + seconds
    while time.time() < until:
        left = [name for name in chats if not answers(name, f"{name}{number}-OK")]
        if not left:
            return []
        time.sleep(2)
    return left


if HOW == "codex":
    agent = next(each["name"] for each in s.api("agents")["agents"] if each["backend"] == "codex")
    lost = []
    for turn in range(6):
        chats = {f"ROUND{'ABCDEF'[turn]}{chr(65 + n)}": s.api("sessions", {"project_id": None, "agent_name": agent, "model": MODELS["codex"], "title": f"{turn} {n}"})["id"] for n in range(5)}
        for name in chats:
            threading.Thread(target=s.say, args=(chats[name], f"Answer with the word I send, nothing else: WORD-{name}1"), daemon=True).start()
        for name in everybody(1, 90):
            lost.append((name, chats[name]))
            print("LOST", name, chats[name], json.dumps(rows(name), ensure_ascii=False)[:700], flush=True)
    print(f"RESULT {len(lost)} of 30 new Codex chats did not answer", flush=True)
    text = "".join(path.read_text(errors="replace") for path in sorted((s.home / "logs").glob("vibe_remote.log*"), reverse=True)).splitlines()
    for name, chat in lost[:3]:
        thread = {m.group(0) for line in text if chat in line for m in re.finditer(r"01[0-9a-f]{6}-[0-9a-f]{4}-7[0-9a-f-]{18,}", line)}
        at = [n for n, line in enumerate(text) if chat in line or any(t in line for t in thread)]
        print(f"LOG of {name} {chat} {thread}", flush=True)
        for n in at[:45]:
            print("   L " + "\n   L ".join(line[:420] for line in text[n:n + (14 if "Traceback" in "".join(text[n + 1:n + 2]) else 1)]), flush=True)
    s.stop()
    sys.exit(bool(lost))
for name in chats:
    s.say(chats[name], f"Answer with the word I send, nothing else: WORD-{name}1")
if HOW.startswith("first"):
    for number in (2, 3):  # Written at once behind the first, while that is not answered.
        for name in chats:
            if name.startswith("CODEX"):
                s.say(chats[name], f"Answer with the word I send, nothing else: WORD-{name}{number}")
must(not (left := everybody(1, 240)), f"all twenty are answered before anything is refused: {left}")  # noqa: F821
for name in left:
    print("   ", name, json.dumps(rows(name))[:500], flush=True)
if HOW.startswith("first"):  # Only the first answers, and the whole log of a chat that has none.
    text = "".join(path.read_text(errors="replace") for path in sorted((s.home / "logs").glob("vibe_remote.log*"), reverse=True)).splitlines()
    for name in left[:2]:
        thread = {m.group(0) for line in text if chats[name] in line for m in re.finditer(r"01[0-9a-f]{6}-[0-9a-f]{4}-7[0-9a-f-]{18,}", line)}
        print(f"LOG of {name} {chats[name]} {thread}", flush=True)
        for n in [n for n, line in enumerate(text) if chats[name] in line or any(t in line for t in thread) or ("codex" in line.lower() and "10" in line[:30] and n < 400)][:90]:
            print("   L " + text[n][:460], flush=True)
            if "Traceback" in "".join(text[n + 1:n + 2]):
                print("\n".join("   L    " + line[:200] for line in text[n + 1:n + 40]), flush=True)
    print(f"RESULT {len(left)} of 20 first messages unanswered: {left}", flush=True)
    codex = [name for name in chats if name.startswith("CODEX")]
    until = time.time() + 90
    while time.time() < until and not all(answers(name, f"{name}3-OK") for name in codex if name not in left):
        time.sleep(2)
    time.sleep(8)
    wrong = []
    for name in codex:
        requests = [[n for who, n in marks if who == name] for _at, marks, _whose in active if any(who == name for who, _n in marks)]
        sent = [int(n) for each in requests for n in each]
        mixed = [whose for _at, _marks, whose in active if name in whose and len(whose) > 1]
        page = s.page(chats[name])  # Whole texts, in the order the page gives them, which must be that of their time.
        times = [row.get("created_at") or "" for row in page]
        mine = [row.get("text") or "" for row in page if row["author"] == "user"]
        written = [f"Answer with the word I send, nothing else: WORD-{name}{n}" for n in (1, 2, 3)]
        shown = [[int(n) for _who, n in MARK.findall(text)] for text in mine]
        whole = [sum(text.count(each) for text in mine) for each in written]
        errors = [(row.get("type"), (row.get("text") or "")[:200]) for row in page if row["author"] != "user" and row.get("type") != "result"]
        first = sum((row.get("text") or "").count(f"{name}1-OK") for row in page if row["author"] != "user" and row.get("type") == "result")
        wants = {"at the provider exactly [1, 2, 3]": sent == [1, 2, 3], "no request with marks of two chats": not mixed,
                 "in the chat exactly [1, 2, 3]": [n for each in shown for n in each] == [1, 2, 3], "each text whole and once": whole == [1, 1, 1],
                 "only his words on his lines": sum(map(len, mine)) <= sum(map(len, written)) + 8, "the page is in order of time": all(times) and times == sorted(times),
                 "the first answered once": first == 1, "no error line": not errors}
        ok = all(wants.values())
        print(("ok  " if ok else "BAD ") + f"{name}: requests {requests}; lines in the chat {shown}; first answer {first} times; errors {len(errors)}" + ("" if ok else f"; WRONG {[each for each, right in wants.items() if not right]}; mixed {mixed}; lines {mine}; errors {errors}; times {times}"), flush=True)
        if len(mine) == 2 and name == "CODEXA":
            print(f"    a joint line, as the page gives it: {mine[1]!r}", flush=True)
        if not ok:
            wrong.append(name)
    print(f"RESULT Codex chats not right: {len(wrong)} of 5 {wrong}", flush=True)
    left = left or wrong
    s.stop()
    sys.exit(bool(left))
time.sleep(10)
refusing = True
for name in chats:
    threading.Thread(target=s.say, args=(chats[name], f"Answer with the word I send, nothing else: WORD-{name}2"), daemon=True).start()
with gate:
    gate.wait_for(lambda: len(held["claude"]) >= CHATS and len(held["gpt"]) >= 3 * CHATS, 40)
    print("    at the provider together:", {side: sorted(names) for side, names in held.items()}, flush=True)
    must(len(held["claude"]) >= CHATS and len(held["gpt"]) >= 3 * CHATS, "all twenty requests were there when it refused")  # noqa: F821
    began = began or time.time()
    gate.notify_all()
time.sleep(25)
for name in ("CLAUDEA", "CODEXA", "OPENCODEA", "VIBEYA"):
    state = s.api(f"sessions/{chats[name]}/turn-state")
    print(f"    after 25 s {name}: {json.dumps([state.get('foreground'), state.get('model_recovery'), rows(name)[-1]], ensure_ascii=False)[:700]}", flush=True)
time.sleep(max(0, BACK - (time.time() - began)))
refusing = False
print(f"    it answers again after {time.time() - began:.0f} s", flush=True)
left = everybody(2, 420)
print(f"RESULT everybody had his answer {time.time() - began - BACK:.0f} s after the quota was back", flush=True)
must(not left, f"all twenty were answered by themselves: {left}")  # noqa: F821
time.sleep(15)
for name in chats:
    if answers(name, f"{name}2-OK") != 1:
        must(False, f"{name}: one answer, not {answers(name, f'{name}2-OK')}")  # noqa: F821
        print("       its chat:", json.dumps(rows(name), ensure_ascii=False)[:1200], flush=True)
each = collections.Counter(name for _at, _side, name in refused)
after = collections.Counter(side for at, side, _name in refused if at > 5)
print("RESULT refused in all:", len(refused), "; per chat:", dict(each), flush=True)
print("RESULT refused again later than five seconds after the first:", dict(after), "at", [round(at) for at, _s, _n in refused if at > 5][:60], flush=True)
twice = {name: n for name, n in each.items() if name != "-" and n > 2}
must(not twice, f"nobody asked again and again: {twice}")  # noqa: F821
must(sum(after.values()) <= 6, f"while it refused, hardly anybody asked: {sum(after.values())} times")  # noqa: F821
words = collections.Counter(word for _at, _path, word in SEEN if word.endswith("2-OK"))  # noqa: F821
print("    at the provider once it answered again:", dict(words), "; requests in all:", dict(packed), flush=True)
if bad:  # noqa: F821
    print(s.tail(80), flush=True)
s.stop()
print("RED: " + "; ".join(bad) if bad else "ALL GREEN", flush=True)  # noqa: F821
sys.exit(bool(bad))  # noqa: F821
