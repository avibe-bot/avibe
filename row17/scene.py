"""Row 17a: the App is started for the first time with a new engine, over a slow line, and somebody writes to a partner meanwhile.

What stands in the chat, word for word, until the answer is there? The provider is the prober's tape, everything else is real.
"""
import json
import secrets
import sys
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent / "halfb"), str(Path(__file__).resolve().parent.parent / "halfb")]
import line  # noqa: E402
import tape  # noqa: E402

PORT = 18972
for n in range(400):
    tape.SCRIPT[f"M-N{n}"] = [("text", f"Answer {n} of the tape.")]


class Service:
    def __init__(self, origin):
        self.origin = origin
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(CookieJar()))

    def call(self, path, data=None, method=None):
        method = method or ("GET" if data is None else "POST")
        head = {"Origin": self.origin, "Accept": "application/json", "Content-Type": "application/json"}
        if method != "GET":
            head["X-Vibe-CSRF-Token"] = self.call("csrf-token")["csrf_token"]
        asked = urllib.request.Request(f"{self.origin}/api/{path}", None if data is None else json.dumps(data).encode(), head, method=method)
        try:
            with self.opener.open(asked, timeout=60) as reply:
                return json.load(reply)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{method} {path}: {error.code} {error.read()[:400]!r}") from None

    def health(self):
        return self.call("models/runtime/status")["runtime"]["status"].get("health")

    def rows(self, chat):
        return self.call(f"sessions/{chat}/messages?limit=100&tail=1")["messages"]

    def say(self, chat, n):
        self.call(f"sessions/{chat}/messages", {"text": f"CASE-M-N{n}", "metadata": {"client_message_id": secrets.token_hex(8)}})


def health_or_none(service):
    try:
        return service.health()
    except (OSError, RuntimeError):  # It is still coming up.
        return None


def prepare(service, work):
    """On the installed version: a provider, a chat, an answer. Returns the chat."""
    tape.serve(PORT, Path(work) / "replay.jsonl")
    end = time.monotonic() + 240
    while health_or_none(service) != "ok":
        if time.monotonic() > end:
            raise SystemExit("the installed version has no engine after 240 s")
        try:
            service.call("models/runtime/install", {})
        except RuntimeError:
            pass
        time.sleep(3)
    source, tries = None, 0
    while source is None:  # In its first seconds the engine is started once more; a person would press again.
        try:
            source = service.call("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name="Tape", base_url=f"http://127.0.0.1:{PORT}/v1", key="inert-6972-fixture"))["source"]
        except RuntimeError as error:
            tries += 1
            if "engine_down" not in str(error) or tries > 6:
                raise
            print(f"    the provider is refused ({str(error)[-60:]}), the engine is {health_or_none(service)}; once more", flush=True)
            time.sleep(5)
    have = service.call("models/agents/vibey/models")["agent"].get("catalog_models") or []
    if tape.MODEL not in {each.get("id") for each in have}:
        service.call("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": tape.MODEL, "origin": "manual"}]}, "PUT")
    service.call(f"models/agents/vibey/chain?model={tape.MODEL}", {"hops": [{"source_id": source["id"], "model_id": tape.MODEL}]}, "PUT")
    folder = Path(work) / "project"
    folder.mkdir(exist_ok=True)
    made = service.call("projects", {"folder_path": str(folder), "display_name": "Row 17"})
    chat = service.call("sessions", {"project_id": made.get("project", made)["id"], "agent_name": "vibey", "model": tape.MODEL, "title": "Row 17"})["id"]
    took = answered(service, chat, 0, 90)
    if took is None:
        raise SystemExit("the installed version does not answer")
    print(f"    on the installed version: answered after {took} s", flush=True)
    return chat


def answered(service, chat, n, seconds):
    service.say(chat, n)
    begin = time.monotonic()
    while time.monotonic() - begin < seconds:
        if any(f"Answer {n} of" in (r.get("text") or "") and r["author"] != "user" for r in service.rows(chat)):
            return round(time.monotonic() - begin, 1)
        time.sleep(0.5)
    return None


def write_while_loading(service, chat, must, look=None, seconds=420):
    """The message is written now. Every new row, every change of the state, and what the page shows."""
    begin, shown, last, seen_words, looked = time.monotonic(), {r["id"] for r in service.rows(chat)}, None, [], -99
    at = lambda: round(time.monotonic() - begin, 1)  # noqa: E731
    first = health_or_none(service)
    print(f"    the engine when he writes: {first}", flush=True)
    service.say(chat, 1)
    done, others = None, []
    while time.monotonic() - begin < seconds:
        try:
            for r in service.rows(chat):
                if r["id"] not in shown:
                    shown.add(r["id"])
                    print(f"  {at():6} s  [{r.get('type')} / {r['author']}] {str(r.get('text'))[:500]!r}", flush=True)
                    if r["author"] != "user" and "Answer 1 of" not in (r.get("text") or ""):
                        others.append(r.get("text"))
            state = service.call(f"sessions/{chat}/turn-state")
            now = {"engine": health_or_none(service), **{k: state.get(k) for k in ("foreground", "in_flight", "pending_input_count")}}
            if now != last:
                last = now
                print(f"  {at():6} s  {json.dumps(now)}", flush=True)
            if look and (at() - looked > 15):
                looked = at()
                words = look(f"at-{int(looked):03d}")
                if words and words not in seen_words:
                    seen_words.append(words)
                    print(f"  {at():6} s  THE PAGE SAYS: {words[-900:]!r}", flush=True)
            if any("Answer 1 of" in (r.get("text") or "") and r["author"] != "user" for r in service.rows(chat)):
                done = at()
                break
        except (OSError, RuntimeError, KeyError) as error:
            print(f"  {at():6} s  {str(error)[:200]}", flush=True)
        time.sleep(1)
    time.sleep(6)
    if look:
        look("answered")
    count = sum("Answer 1 of" in (r.get("text") or "") and r["author"] != "user" for r in service.rows(chat))
    must(first != "ok", "he wrote while the engine was not there yet")
    must(done is not None and count == 1, f"his message is answered by itself after {done} s, {count} time(s)")
    must(not others, f"nothing else was said in the chat meanwhile: {others}")
    took = answered(service, chat, 2, 60)
    must(took is not None, f"and the next message after {took} s")
    print("    through the line:", json.dumps(line.passed[-14:]), flush=True)


def write_on(service, chat, must, look=None, seconds=600):
    """Since avibe-bot/avibe#7189: the engine of the version before answers, the new one takes over. He writes all the while."""
    began, shown, waits, seen, n = time.monotonic(), {r["id"] for r in service.rows(chat)}, [], [], 0
    at = lambda: round(time.monotonic() - began, 1)  # noqa: E731

    def engine():
        try:
            return service.call("models/runtime/status")["runtime"].get("running_release")
        except (OSError, RuntimeError):
            return None

    after = 0
    while after < 4 and at() < seconds and n < 390:
        n += 1
        sent, took = at(), answered(service, chat, n, 120)
        waits.append(took)
        now = engine()
        if now and (not seen or seen[-1][1] != now):
            seen.append((at(), now))
            print(f"  {at():6} s  the engine that runs: {now}", flush=True)
            after = 0
        after += len({each for _, each in seen}) > 1
        if n == 1 or took is None or took > 3:
            print(f"  {sent:6} s  message {n}: answered after {took} s", flush=True)
        if look and (n == 1 or after == 1):
            print(f"  {at():6} s  THE PAGE SAYS: {(look(f'message-{n:03}') or '')[-700:]!r}", flush=True)
        time.sleep(1.5)
    said = [r for r in service.rows(chat) if r["id"] not in shown and r["author"] != "user"]
    texts = [r.get("text") or "" for r in said]
    missing = [k for k in range(max(1, n - 40), n + 1) if sum(f"Answer {k} of" in t for t in texts) != 1]
    must(None not in waits, f"{n} messages, every one answered; the first after {waits[0]} s, the longest wait {max(w or 9999 for w in waits)} s")
    must(waits[0] is not None and waits[0] < 15, "he was answered at once, by the engine of the version before")
    must(not missing, f"each answered once: {missing or 'yes'}")
    must(not [t for t in texts if "of the tape" not in t], f"nothing else was said: {[t for t in texts if 'of the tape' not in t]}")
    must(len(seen) == 2, f"the engines that ran, and since when: {seen}")
    print("    through the line:", json.dumps(line.passed[-14:]), flush=True)


def first_day(service, work, must, look=None, ready=None):
    """avibe-bot/avibe#7234, #7236, #7239: a new machine and no net. A key, the end of the setup, a message; the net comes back, he is answered by itself."""
    began = time.monotonic()
    at = lambda: round(time.monotonic() - began, 1)  # noqa: E731
    away = lambda: round(line.OFF_UNTIL[0] - time.monotonic(), 1)  # noqa: E731
    tape.serve(PORT, Path(work) / "replay.jsonl")
    end = time.monotonic() + 120
    while "vibey" not in {each["backend"] for each in service.call("agents")["agents"]}:
        if time.monotonic() > end:
            raise SystemExit("no Vibey after 120 s")
        time.sleep(1)
    while (state := service.call("models/runtime/status")["runtime"]["status"]).get("error_reason") is None and at() < 90:
        time.sleep(1)
    print(f"  {at():6} s  the engine: {state.get('health')}, {state.get('error_reason')}; the net is away for {away()} s more", flush=True)
    if ready:
        ready()
    asked = time.monotonic()
    source = service.call("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name="Tape", base_url=f"http://127.0.0.1:{PORT}/v1", key="inert-6972-fixture"))["source"]
    must(health_or_none(service) != "ok" and away() > 0, f"without an engine and without a net the key is taken after {time.monotonic() - asked:.1f} s")
    have = service.call("models/agents/vibey/models")["agent"].get("catalog_models") or []
    print(f"    Vibey's models by itself: {[each.get('id') for each in have]}", flush=True)
    if tape.MODEL not in {each.get("id") for each in have}:
        service.call("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": tape.MODEL, "origin": "manual"}]}, "PUT")
    service.call(f"models/agents/vibey/chain?model={tape.MODEL}", {"hops": [{"source_id": source["id"], "model_id": tape.MODEL}]}, "PUT")
    service.call("config", {"setup_completed": True, "language": "zh"})
    folder = Path(work) / "project"
    folder.mkdir(exist_ok=True)
    made = service.call("projects", {"folder_path": str(folder), "display_name": "First day"})
    chat = service.call("sessions", {"project_id": made.get("project", made)["id"], "agent_name": "vibey", "model": tape.MODEL, "title": "First day"})["id"]
    must(health_or_none(service) != "ok" and away() > 30, f"he writes with the engine {health_or_none(service)} and the net away for {away()} s more")
    service.say(chat, 1)
    done, others, shown, told, looked = None, [], set(), None, -99
    while done is None and away() > -560:
        try:
            for r in service.rows(chat):
                if r["id"] not in shown:
                    shown.add(r["id"])
                    print(f"  {at():6} s  [{r.get('type')} / {r['author']}] {str(r.get('text'))[:400]!r}", flush=True)
                    if r["author"] != "user":
                        if "Answer 1 of" in (r.get("text") or ""):
                            done = -away()
                        else:
                            others.append(r.get("text"))
            waits = service.call(f"sessions/{chat}/turn-state").get("model_recovery") or []
            if told is None and any(each.get("reason") == "engine_missing" for each in waits):
                told = at()
            if look and at() - looked > 40:
                looked = at()
                print(f"  {at():6} s  THE PAGE SAYS: {(look(f'first-{int(looked):03}', chat) or '')[-500:]!r}", flush=True)
        except (OSError, RuntimeError, KeyError) as error:
            print(f"  {at():6} s  {str(error)[:200]}", flush=True)
        time.sleep(1)
    time.sleep(5)
    if look:
        print(f"  {at():6} s  THE PAGE SAYS: {(look('first-answered', chat) or '')[-500:]!r}", flush=True)
    count = sum("Answer 1 of" in (r.get("text") or "") and r["author"] != "user" for r in service.rows(chat))
    must(told is not None, f"the page was told that the engine is missing, after {told} s")
    must(done is not None and count == 1, f"answered by itself {None if done is None else round(done, 1)} s after the net was back, {count} time(s)")
    must(not others, f"nothing else was said: {others}")
    took = answered(service, chat, 2, 60)
    must(took is not None, f"and the next message after {took} s")
    print("    through the line:", json.dumps(line.passed[-8:]), flush=True)
