"""What Codex draws itself (#7198, #7224): the real Codex draws with its own tool, in a real service. Only the provider behind Codex is a stand-in.

    python codex14.py VENV WORKDIR LABEL twice|once
"""
import re
import subprocess
import sys
import time
import urllib.request

EXPECTS = sys.argv[4]
sys.argv = [sys.argv[0], sys.argv[1], sys.argv[1], sys.argv[2]]  # As ``talk`` reads them: old, new, workdir.
LABEL = {"twice": "before the repair of the double picture", "once": "with it"}[EXPECTS]
DRAWN = {"twice": "P\nP", "once": "P"}[EXPECTS]

import draws  # noqa: E402
import talk  # noqa: E402
from talk import BASE, HOME, NEW, WORK, api, env, must, page, rows, until, up, vibe  # noqa: E402


def idle(chat):
    state = api(f"sessions/{chat}/turn-state")
    return state["foreground"] == "idle" and not state["in_flight"] and not state["pending_input_count"]


def ask(chat, *steps):
    """He asks; Codex does these steps; what he sees of it, with P for a picture that opens."""
    before = [row["id"] for row in page(chat)]
    n = len(draws.seen)
    api(f"sessions/{chat}/messages", {"text": "\n".join(("Draw a cat.", "STEPS", *steps)), "metadata": {"client_message_id": talk.secrets.token_hex(8)}})
    try:
        until(lambda: len(draws.seen) >= n + len(steps), 90, f"Codex has done {steps}")
    except SystemExit:
        print("THE PAGE", [(row["author"], row["type"], (row["text"] or "")[:400]) for row in page(chat)], "\nTHE MODEL", draws.seen[n:], flush=True)
        raise
    for _ in range(2):
        until(lambda: idle(chat), 90, "it is idle")
        time.sleep(3)
    return [show(row["text"]) for row in page(chat) if row["id"] not in before and row["author"] == "agent" and row["type"] == "result"]


def show(text):
    def picture(found):
        with api.opener.open(urllib.request.Request(BASE + found[1].replace("&amp;", "&"), headers={"Origin": BASE}), timeout=30) as reply:
            body = reply.read()
            return "P" if reply.status == 200 and body[:4] == b"\x89PNG" else f"(does not open: {reply.status} {body[:20]!r})"
    return re.sub(r"!\[[^\]]*\]\((/api/media/[^)]+)\)", picture, text)


def main():
    for folder in (WORK / "home", HOME, WORK / "project"):
        folder.mkdir(parents=True)
    draws.serve(29613)
    draws.sign_in(WORK / "home" / ".codex", 29613)
    seed = talk.SEED.replace("c.save(", "c.agents.codex.enabled = True; c.agents.codex.auto_update = False; c.save(")
    subprocess.run([f"{NEW}/bin/python", "-c", seed], env=env(NEW), cwd=WORK, check=True, timeout=60)
    print(subprocess.run(["codex", "--version"], env=env(NEW), capture_output=True, text=True).stdout.strip(), flush=True)
    up(NEW, LABEL)
    if "codex" not in {each["name"] for each in api("agents")["agents"]}:
        vibe(NEW, "agent", "create", "codex", "--backend", "codex")
    api("models/agents/codex/mode", {"mode": "direct"}, "PATCH")  # With its own sign-in: through the Hub Codex never draws.
    project = api("projects", {"folder_path": str(WORK / "project")})
    project = project.get("project", project)["id"]

    def chat():
        return api("sessions", {"agent_backend": "codex", "agent_name": "codex", "project_id": project, "model": "gpt-5.5"})["id"]

    old_way = ask(chat(), "draw", "say: Here it is.")
    must(old_way == [f"Here it is.\n\n{DRAWN}"], f"the old way, as in the stable: the picture hangs on its last message: {old_way}")
    must(draws.pictures and list((WORK / "home/.codex/generated_images").glob("*/*.png")), f"Codex has drawn it with its own tool: {len(draws.pictures)}")

    for switch in ("+every", "+codex", "+slip"):
        vibe(NEW, "bot", "speaking", switch, "on")
    one = chat()
    words = ask(one, "draw", f"run: vibe send {one} <<< 'Here it is.'", "say: {}")
    must(words == ["Here it is.", f"Generated image:\n\n{DRAWN}"], f"it says so and shows nothing itself: {words}")
    itself = ask(one, "draw", f"run: vibe send {one} <<< 'Here it is. LINK'", "say: {}")
    must(itself == ["Here it is. P"], f"it shows the picture itself: once: {itself}")
    silent = ask(one, "draw", "say: Here it is.")
    must(silent == [f"Here it is.\n\n{DRAWN}"], f"it tells him nothing: {silent}")
    lines = rows("SELECT count(*) FROM message_deliveries WHERE session_id=? AND dedupe_key LIKE 'closing_net:%'", one)[0][0]
    must(lines == 0, f"it is asked about lost words {lines} times")
    without = ask(one, f"run: vibe send {one} <<< 'No picture.'", "say: {}")
    must(without == ["No picture."], f"the next Turn, without one: {without}")
    must(not draws.errors, f"the stand-in was sound {draws.errors}")
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    sys.exit(bool(talk.bad))


main()
