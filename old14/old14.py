"""Row 4 of 3.3.0: a chat that was begun on 3.2.14 goes on after the update. The real versions, the real program; the model is a stand-in.

    python old14.py OLD_VENV NEW_VENV WORKDIR vibey|claude|codex|opencode        (run by NEW_VENV's python)
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time

OLD, NEW, WORK_, BACKEND = sys.argv[1:5]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.argv = [sys.argv[0], OLD, NEW, WORK_]
import talk  # noqa: E402
sys.argv = [sys.argv[0], WORK_, BACKEND]
import other  # noqa: E402
from talk import HOME, PORT, WORK, api, must, page, rows, until, up, vibe  # noqa: E402

MODEL, FINAL = other.MODEL, "The final message, in words."


def env(venv):
    return {**other._plain(venv), "NO_PROXY": "127.0.0.1,localhost", "VIBE_MODEL_HUB_ENABLED": "1", "VIBE_TMUX_OFFLINE": "1", "VIBE_GIT_OFFLINE": "1",
            "VIBE_RIPGREP_OFFLINE": "1", "VIBE_VOICE_CODEC_OFFLINE": "1", "VIBE_CLOUDFLARED_OFFLINE": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "PATH": f"{venv}/bin:{os.environ['PATH']}"}


talk.env = other.env = env
other.FINAL = FINAL
nets, inputs = [], []


def answer(messages):
    """It speaks where its input has an address, and else it answers in its final message, as it always did."""
    last = messages[-1]
    said = "\n".join(other.texts(last)) if last["role"] == "user" else ""
    raw = json.dumps(last["content"], ensure_ascii=False)
    if said.strip():
        inputs.append(said)
    if "tool_result" in raw:
        other.FINAL = "{}"
        return None
    other.FINAL = FINAL
    if found := re.findall(r"has been told nothing since their last message[^\n]*?vibe send (\S+);", said):
        nets.append(found[-1])
        other.FINAL = "{}" if "PLEASE QUIET" in raw + "".join(inputs[-2:]) else FINAL
        return None
    if "PLEASE QUIET" in said:
        other.FINAL = "{}"
        return None
    topic = re.findall(r"\[Topic (\S+/\d+)", said)
    if topic and "PLEASE ANSWER" in said:
        return f"vibe send {topic[-1]} <<'M'\nHeard: {re.findall(r'(First|Second) tea', said)[-1]}.\nM"
    return None


other.answer = answer


def main():
    for folder in (WORK / "home", HOME, WORK / "project"):
        folder.mkdir(parents=True)
    seed = talk.SEED
    if BACKEND != "vibey":
        program = shutil.which(BACKEND) or str(next(Path(NEW).glob("lib/python3*/site-packages/claude_agent_sdk/_bundled/claude")))
        print(f"== {BACKEND}: {subprocess.run([program, '--version'], capture_output=True, text=True).stdout.strip()}", flush=True)
        seed = seed.replace("c.save(", f"c.agents.{BACKEND}.enabled = True; c.agents.{BACKEND}.cli_path = {program!r}; c.save(")
    threading.Thread(target=talk.ThreadingHTTPServer(("127.0.0.1", PORT), other.Other).serve_forever, daemon=True).start()
    subprocess.run([f"{OLD}/bin/python", "-c", seed], env=env(OLD), cwd=WORK, check=True, timeout=60)
    up(OLD, "the old one")
    api("models/runtime/install", {})
    until(lambda: api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 240, "the engine is there")
    until(lambda: talk.model_source() or True, 240, "the stand-in is a source")
    if BACKEND != "vibey":
        source = api("models/sources")["sources"][0]
        api(f"models/agents/{BACKEND}/mode", {"mode": "hub"}, "PATCH")
        row = {"id": MODEL, "origin": "manual"}
        if BACKEND == "opencode":
            api("models/agents/opencode/sources", {"order": [source["id"]]}, "PUT")
            row.update(supports_reasoning=True, reasoning_efforts=["high"], native_protocol="anthropic")
        old = api(f"models/agents/{BACKEND}/models")["agent"].get("catalog_models") or []
        if MODEL not in {each.get("id") for each in old}:
            api(f"models/agents/{BACKEND}/models", {"baseline": old, "models": [*old, row]}, "PUT")
        api(f"models/agents/{BACKEND}/chain?model={MODEL}", {"hops": [{"source_id": source["id"], "model_id": MODEL}]}, "PUT")
    project = api("projects", {"folder_path": str(WORK / "project")})
    project = project.get("project", project)["id"]
    api("agents", {"name": "other", "backend": BACKEND, "model": MODEL, "system_prompt": "Short."})
    chat = api("sessions", {"project_id": project, "agent_name": "other", "model": MODEL})["id"]

    def his(words, seconds=180):
        at = len(page(chat))
        other.say(chat, words)
        until(lambda: len(page(chat)) > at, 30, "his words stand there")
        time.sleep(3)
        other.idle(chat, seconds)
        return [(row["author"], row["text"]) for row in page(chat)[at + 1:]]

    for words in ("Old one. PLEASE ANSWER", "Old two. PLEASE ANSWER"):
        got = his(words)
        must(got == [("agent", FINAL)], f"3.2.14: {words}: its final message is the answer: {got}")
    before = [(row["id"], row["text"]) for row in page(chat)]
    vibe(OLD, "stop")
    up(NEW, "the new one")
    until(lambda: api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 240, "its engine is there")
    must([(row["id"], row["text"]) for row in page(chat)] == before, "the old chat stands there as it was")
    got = his("First tea. PLEASE ANSWER")
    print("    above it:", json.dumps(inputs[-1][:700] if inputs else "", ensure_ascii=False), flush=True)
    must(got == [("agent", "Heard: First.")], f"the first question after the update is answered once: {got}")
    must(his("Second tea. PLEASE ANSWER") == [("agent", "Heard: Second.")], "the second too")
    asked = len(nets)
    got = his("Third tea, as ever.")
    must(got == [("agent", FINAL)] and len(nets) == asked + 1, f"answered in the final message out of habit: he is shown it, once: {got}; asked {len(nets) - asked} times")
    got = his("Thanks, no need to answer. PLEASE QUIET")
    must(got == [], f"silence stays silence: {got}")
    texts = [row["text"] or "" for row in page(chat)]
    must(not any("{" in text or "Nobody reads" in text or "vibe send" in text for text in texts), f"no slip and no line of ours stands in the chat: {texts}")
    must(rows("SELECT count(*) FROM session_turns WHERE session_id=? AND state!='terminal'", chat)[0][0] == 0, "nothing hangs")
    vibe(NEW, "stop")
    # The way back: the old version opens the chat, with what was said meanwhile.
    up(OLD, "the old one again")
    until(lambda: api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 240, "its engine is there")
    now = [(row["author"], row["type"], row["text"] or "") for row in page(chat)]
    must([text for _, _, text in now] == texts, f"3.2.14 shows every message of it, and nothing else: {now[4:]}")
    got = his("Back again. PLEASE ANSWER")
    must(any(who == "agent" and text for who, text in got), f"and answers there: {got}")
    vibe(OLD, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


if __name__ == "__main__":
    try:
        code = main()
    except (SystemExit, Exception) as stop:
        print(f"BAD {type(stop).__name__} {stop}", flush=True)
        code = 1
    finally:
        for venv in (NEW, OLD):
            subprocess.run([f"{venv}/bin/vibe", "stop"], env=env(venv), capture_output=True, timeout=120)
    os._exit(code)
