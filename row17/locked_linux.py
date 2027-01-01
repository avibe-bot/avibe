"""The scene of locked.py on an installed package, for its green half before the signed App is there. locked_linux.py WORK VENV. Real clock, real engine."""
import sys
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
import kit  # noqa: E402
import locked  # noqa: E402
import scene  # noqa: E402

WORK, VENV, bad = Path(sys.argv[1]).resolve(), sys.argv[2], []


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


s, service = kit.Service(VENV, WORK), scene.Service("http://127.0.0.1:5123")
for folder in (WORK / "home", s.home, kit.PROBE):
    folder.mkdir(parents=True, exist_ok=True)
s.python(kit.SEED)


def start():
    s.vibe("start")
    locked.until(lambda: service.call("version")["current"], 120, "the service answers")


try:
    start()
    locked.provider(service)
    s.stop()
    print("    Claude Code on its own way:", locked.own_way(WORK / "home", s.home / "config/config.json", []), flush=True)
    start()
    made = locked.chats(service, WORK)
    s.stop()
    locked.KILL.set()
    start()
    locked.locked(service, made, must)
except SystemExit as error:
    must(False, f"the walk did not come to its end: {str(error)[:1500]}")
finally:
    locked.KILL.clear()
    if bad:
        print(s.tail(60), flush=True)
    s.stop()
print("RESULT row h on Linux: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)
sys.exit(bool(bad))
