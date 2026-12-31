"""A `vibe send` that meets a restart: what does he read? The real service, Turn, command line and page; only the model is a stand-in.

    python away.py VENV WORKDIR
The words come once where the model sends them again, and once where it does not, also after one more restart."""
import json, os, subprocess, sys, time
from pathlib import Path

VENV = sys.argv[1]
sys.argv = [sys.argv[0], VENV, VENV, sys.argv[2]]
sys.path.insert(0, str(Path(__file__).parent))
import talk  # noqa: E402
from talk import HOME, MODEL, WORK, api, idle, must, page, say, settled, texts, until, up, vibe  # noqa: E402

GATE, BIN = WORK / "gate", WORK / "bin"
plain = talk.env
OFFLINE = {**{key: os.environ[key] for key in ("VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH", "NO_PROXY") if key in os.environ}, "VIBE_MODEL_HUB_ENABLED": "1", "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0",
           **{key: "1" for key in ("VIBE_TMUX_OFFLINE", "VIBE_GIT_OFFLINE", "VIBE_RIPGREP_OFFLINE", "VIBE_VOICE_CODEC_OFFLINE", "VIBE_CLOUDFLARED_OFFLINE")}}
talk.env = lambda venv: {**plain(venv), **OFFLINE, "PATH": f"{BIN}:{plain(venv)['PATH']}"}
WORDS, seen = "It is 42: 四十二，「对」", []


def answer(messages):
    last = messages[-1]
    raw = json.dumps(last["content"], ensure_ascii=False)
    asked = "\n".join(text for message in messages if message["role"] == "user" for text in texts(message))
    if "tool_result" in raw:
        seen.append(raw[-420:])
        if "Send it again" in raw and "STUBBORN" not in asked.rpartition("[Topic")[2]:
            return f"vibe send main <<'M'\n{WORDS}\nM"
        return {"final": "{}"}
    said = "\n".join(texts(last))
    return f"vibe send main <<'M'\n{WORDS}\nM" if "tea" in said and "[Topic" in said else {"final": "{}"}


talk.answer = answer


def one(name, question):
    before = len(page("ses_main"))
    seen.clear()
    GATE.write_text("wait")
    say("ses_main", question)
    until(lambda: (WORK / "waiting").exists(), 60, "its command has begun, and waits for the service to be gone")
    # The first half of a restart, as its supervisor does it. A full `vibe stop` would end the command as well.
    subprocess.run([f"{VENV}/bin/python", "-c", "from vibe import runtime\nassert runtime.stop_ui(stop_remote_access=False) and runtime.stop_service(shutdown_reason='restart')"],
                   env=talk.env(VENV), cwd=WORK, check=True, timeout=90)
    GATE.unlink()  # Now nobody is there, and its command goes on.
    until(lambda: not (WORK / "waiting").exists(), 30, "its command has gone on without a service")
    time.sleep(5)  # It is over, long before anybody is there again.
    up(VENV, f"{name}: again")
    until(lambda: seen, 120, "the Turn goes on and the model reads what became of its command")
    settled(150)
    must("Send it again" in seen[0], f"{name}: the model is told to send it again: {seen[0][-200:]!r}")
    told = lambda: [(row["author"], row["text"]) for row in page("ses_main")[before:]]  # noqa: E731
    must(told() == [("user", question), ("agent", WORDS)], f"{name}: he reads the words, once: {told()}")
    vibe(VENV, "stop")
    up(VENV, f"{name}: once more")
    time.sleep(6)
    settled(90)
    must(told() == [("user", question), ("agent", WORDS)], f"{name}: and once after another restart: {told()}")


def main():
    for folder in (WORK / "home", HOME, BIN):
        folder.mkdir(parents=True)
    # Only a vibe send of the Agent waits here, until the service is gone. Everything else goes straight on.
    (BIN / "vibe").write_text(f"""#!/bin/bash
if [ "$1" = send ] && [ -e {GATE} ]; then
  touch {WORK}/waiting
  while [ -e {GATE} ]; do sleep 0.1; done
  rm -f {WORK}/waiting
fi
exec {VENV}/bin/vibe "$@"
""")
    (BIN / "vibe").chmod(0o755)
    talk.threading.Thread(target=talk.ThreadingHTTPServer(("127.0.0.1", talk.PORT), talk.Handler).serve_forever, daemon=True).start()
    subprocess.run([f"{VENV}/bin/python", "-c", talk.SEED], env=talk.env(VENV), cwd=WORK, check=True, timeout=60)
    up(VENV, "the service")
    until(lambda: api("models/runtime/install", {}) is not None, 60, "the engine is asked for")
    until(lambda: api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 90, "the engine is there")
    until(lambda: talk.model_source() or True, 240, "the stand-in is a source")
    api("sessions/main")
    api("sessions/ses_main", {"model": MODEL}, "PATCH")
    one("it says it again", "Green tea?")
    one("it does not", "Black tea? STUBBORN")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


try:
    code = main()
except SystemExit as stop:
    print("BAD", str(stop)[:6000], flush=True); code = 1
finally:
    subprocess.run([f"{VENV}/bin/vibe", "stop"], env=talk.env(VENV), capture_output=True, timeout=120)
os._exit(code)
