"""The scene of row 17a without the App, to try the script itself. scene_linux.py WORK OLD_VENV NEW_VENV"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "halfb"), str(HERE)]
import kit  # noqa: E402
import scene  # noqa: E402

WORK, OLD, NEW = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]
bad = []


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


proxy, plain = scene.line.open_line(), kit.Service.env
s = kit.Service(OLD, WORK)
for folder in (WORK / "home", s.home):
    folder.mkdir(parents=True, exist_ok=True)
s.env = lambda: {**plain(s), "HTTPS_PROXY": proxy, "https_proxy": proxy, "NO_PROXY": "127.0.0.1,localhost"}
s.python(kit.SEED)
s.vibe("start")
s.until(lambda: "vibey" in {each["backend"] for each in s.api("agents")["agents"]}, 120, "the backend is there")
service = scene.Service(kit.BASE)
chat = scene.prepare(service, WORK)
s.stop()
scene.line.RATE[0] = 625_000
s.venv = str(NEW)
s.vibe("start")
s.until(lambda: s.api("version")["current"], 120, "the service answers")
scene.write_on(service, chat, must, lambda name: name)
s.stop()
print("RESULT the scene: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)
os._exit(bool(bad))
