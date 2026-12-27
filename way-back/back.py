"""An ordinary chat that speaks by `vibe send`, over the way back: words sent, one changed, an emoji of either side.

    python back.py OLD_VENV NEW_VENV WORKDIR

The new version, the one before it with the key still on, the new one, the one before with the key off, the new one again.
Each time the chat opens as it was, he is answered, and what stood there stands there. Real service, a stand-in model.
"""
import json
import re
import subprocess
import threading
import time

import talk
from talk import HOME, MODEL, NEW, OLD, WORK, api, env, heard, must, page, react, rows, say, settled, told, until, up, vibe, worn  # noqa: F401


def answer(messages):
    last = messages[-1]
    said = "\n".join(talk.texts(last)) if last["role"] == "user" else ""
    found = re.findall(r"\[Topic (ses\w+)/(\d+)", said)
    if found and "PLEASE" in said:
        ref = "/".join(found[-1])
        words = f"Heard {found[-1][1]}."
        if "PLEASE CHANGE" in said:
            return (f"out=$(vibe send {ref} <<'M'\nFirst draft.\nM\n); echo \"$out\"; mine=$(echo \"$out\" | grep -o 'ses[a-z0-9]*/[0-9]*' | head -1); "
                    f"vibe send --edit $mine <<'M'\n{words}\nM\nvibe send --react 👍 {ref}")
        return f"vibe send {ref} <<'M'\n{words}\nM"
    return {"final": "The final message."}


def key(venv, on):
    vibe(venv, "bot", "speaking", "+every", "on" if on else "off")


def idle(chat):
    def at_rest():
        state = api(f"sessions/{chat}/turn-state")
        return state["foreground"] == "idle" and not state["in_flight"] and not state["pending_input_count"]
    until(at_rest, 90, "the Turn has ended")
    time.sleep(1.5)
    until(at_rest, 90, "the Turn has ended")


def seen(chat):
    """What he sees: whose, which words, which emoji."""
    return [(row["author"], row["text"], " ".join(each["emoji"] for each in row.get("reactions") or [])) for row in page(chat) if row["type"] in ("user", "result")]


def main():
    for folder in (WORK / "home", HOME, WORK / "project"):
        folder.mkdir(parents=True)
    talk.answer = answer
    threading.Thread(target=talk.ThreadingHTTPServer(("127.0.0.1", talk.PORT), talk.Handler).serve_forever, daemon=True).start()
    subprocess.run([f"{NEW}/bin/python", "-c", talk.SEED], env=env(NEW), cwd=WORK, check=True, timeout=60)
    up(NEW, "new")
    until(lambda: talk.model_source() or True, 240, "the stand-in is a source")
    api("settings/experimental/topic-list", {"enabled": True}, "PUT")
    project = api("projects", {"folder_path": str(WORK / "project")})
    project = project.get("project", project)["id"]
    chat = api("sessions", {"agent_backend": "vibey", "project_id": project, "model": MODEL})["id"]
    api(f"sessions/{chat}", {"model": MODEL}, "PATCH")

    say(chat, "Before the key.")
    until(lambda: ("agent", "The final message.", "") in seen(chat), 90, "answered the old way")
    idle(chat)
    key(NEW, True)
    first = say(chat, "First tea. PLEASE CHANGE")
    answered = heard(chat, first)
    idle(chat)
    must(told("From now on you speak with `vibe send`") == 1, "the change of the way is told once")
    react(chat, answered, "🎉")
    stands = seen(chat)
    must(stands[-2:] == [("user", "First tea. PLEASE CHANGE", "👍"), ("agent", f"Heard {first['number']}.", "🎉")], f"new: sent, changed, an emoji of either side: {stands[-2:]}")
    must(len(stands) == 4 and not any("First draft" in words for _, words, _ in stands), f"new: the words once, as changed: {stands}")
    idle(chat)
    vibe(NEW, "stop")

    up(OLD, "the version before, key still on")
    must(seen(chat) == stands, f"old, key on: the chat opens as it was: {seen(chat)}")
    second = say(chat, "Second tea. PLEASE ANSWER")
    heard(chat, second)
    idle(chat)
    must(seen(chat)[:4] == stands and len(seen(chat)) == 6, "old, key on: he is answered, once")
    stands = seen(chat)
    vibe(OLD, "stop")

    up(NEW, "new again")
    must(seen(chat) == stands, "new again: the chat opens as it was")
    third = say(chat, "Third tea. PLEASE CHANGE")
    heard(chat, third)
    idle(chat)
    stands = seen(chat)
    must(len(stands) == 8 and stands[-1] == ("agent", f"Heard {third['number']}.", "") and stands[-2][2] == "👍", f"new again: sent and changed as before: {stands[-2:]}")
    key(NEW, False)
    vibe(NEW, "stop")

    up(OLD, "the version before, key off")
    must(seen(chat) == stands, "old, key off: the chat opens as it was")
    say(chat, "Fourth tea. PLEASE ANSWER")
    until(lambda: seen(chat)[-1] == ("agent", "The final message.", ""), 90, "the final message is shown again")
    idle(chat)
    must(seen(chat)[:8] == stands and len(seen(chat)) == 10, f"old, key off: he is answered by the final message, once: {seen(chat)[-2:]}")
    unread = api(f"sessions/{chat}/bootstrap")["unread_count"]
    must(unread >= 1, f"old, key off: the answer is unread like any other ({unread})")
    stands = seen(chat)
    vibe(OLD, "stop")

    up(NEW, "new, for good")
    key(NEW, True)
    must(seen(chat) == stands, "new, for good: the chat opens as it was")
    fifth = say(chat, "Fifth tea. PLEASE ANSWER")
    heard(chat, fifth)
    idle(chat)
    must(seen(chat)[:10] == stands and len(seen(chat)) == 12, "new, for good: he is answered, once")
    must(told("From now on you speak with `vibe send`") == 2, f"the change is told again after the time in between, and only then: {told('From now on you speak with `vibe send`')}")
    vibe(NEW, "stop")
    broken = [line for path in (HOME / "logs").glob("vibe_*.log") for line in path.read_text(errors="replace").splitlines()
              if "Traceback" in line or "IntegrityError" in line or "OperationalError" in line]
    must(not broken, f"no fault in the logs: {len(broken)} {broken[:3]}")
    print(json.dumps(stands, ensure_ascii=False))
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


try:
    code = main()
except SystemExit as stop:
    print(f"BAD {stop}", flush=True)
    code = 1
finally:
    for venv in (NEW, OLD):
        subprocess.run([f"{venv}/bin/vibe", "stop"], env=env(venv), capture_output=True, timeout=120)
raise SystemExit(code)
