#!/usr/bin/env python3
"""pushwalk.py against a made-up avibe.bot, with pictures: every step but real messages. No account, no mail, no box.
mock.py agreed|repaired   (the script as it had its yes, or as it is now). Made-up address and codes only, so all may be printed."""
import importlib.util, os, re, subprocess, sys, tempfile, time
from pathlib import Path

HERE, OUT, WHICH = Path(__file__).parent, Path(os.environ["WALK_ARTIFACTS"]), sys.argv[1]
T = Path(tempfile.mkdtemp())
os.environ.update(WALK_CURRENT="Personal workstation", WALK_OLDER="Shared workspace", WALK_CODES="2", WALK_SIGNALS=str(T), WALK_BOX="none",
                  WALK_KEY=str(T / "none"), GITHUB_RUN_ID=os.environ.get("GITHUB_RUN_ID", "1"))
sys.path.insert(0, str(HERE)); sys.argv = ["pushwalk.py", "rehearsal"]
import box
spec = importlib.util.spec_from_file_location("walk", HERE / ("pushwalk_agreed.py" if WHICH == "agreed" else "pushwalk.py"))
w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)
box.box_head = lambda: "a made-up head"
w.account = lambda: "normal@example.test"
shots, plain, red = [0], w.row, []


def shot(name):
    shots[0] += 1
    (OUT / f"{shots[0]:02d}-{re.sub('[^a-zA-Z0-9]+', '-', name)[:60]}.png").write_bytes(subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True, timeout=60).stdout)


def row(kind, sentence, *numbers, about=""):
    plain(kind, sentence, *numbers, about=about)
    shot(f"{kind} {about} {sentence}")


w.row = row


def step(name, call):
    print(f"[mock] {name}", flush=True)
    try:
        call(); print(f"[mock] ok   {name}", flush=True)
    except w.Stop as stop:
        red.append(name); print(f"[mock] BAD  {name}: {stop.sentence} {stop.numbers} {stop.about}", flush=True)
    except Exception as error:  # noqa: BLE001
        red.append(name); print(f"[mock] BAD  {name}: {error!r}", flush=True)
    shot(f"after {name}")
    if name in red:
        print("[mock] on the page:", " | ".join(x for n in w.nodes() for x in (n.get("text"), n.get("content-desc")) if x)[:900], flush=True)


def fresh():
    w.adb("shell", "pm", "clear", w.PACKAGE); box.Request.asked = 0


subprocess.run(["adb", "install", "-r", os.environ["NEW_APK"]], check=True, timeout=240)
w.code = lambda request: "123456"
step("a wrong code is refused", w.rehearsal)
if not w.results or not w.results[-1]: red.append("the refusal was not seen")
if WHICH == "repaired":
    fresh(); w.code = lambda request: "654321"
    step("sign in with the right code", lambda: (w.start(), w.sign_in("normal@example.test")))
    step("open the current one", lambda: w.open_avibe(w.CURRENT, "the current Avibe"))
    step("turn notifications on; the limit stands there, for no relay answers here", w.turned_on)
    step("closed by the system", w.closed_by_the_system)
    w.adb("shell", stdin=f"su 2000 cmd notification post -t Partner walk 'PUSHWALK 10 {int(time.time())}'\n"); time.sleep(3)
    step("press a notification in the shade", lambda: w.tap(10))
    step("to the older one", lambda: (w.start(), w.switch_to(w.OLDER, "the older Avibe")))
    step("closed by the system, older", w.closed_by_the_system)
    step("back to the current one", lambda: (w.start(), w.switch_to(w.CURRENT, "the current Avibe")))
    step("sign out", w.sign_out)
    step("sign in again", lambda: w.sign_in("normal@example.test"))
    step("open it again", lambda: w.open_avibe(w.CURRENT, "the current Avibe"))
    step("closed by the system, last", w.closed_by_the_system)
print(f"=== mock {WHICH}: {len(red)} red {red} ===", flush=True); sys.exit(bool(red))
