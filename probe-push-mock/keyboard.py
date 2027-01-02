#!/usr/bin/env python3
"""Can a person send the code while the keyboard covers the button? By its own arrow, and by scrolling, on a usual and a small screen.
The made-up server says whether a request came. keyboard.py"""
import json, os, re, ssl, subprocess, sys, time, urllib.request
from pathlib import Path
sys.argv = ["pushwalk.py", "rehearsal"]; T = os.environ["WALK_ARTIFACTS"]
os.environ.update(WALK_CURRENT="x", WALK_CODES="9", WALK_SIGNALS=T, WALK_BOX="none", WALK_KEY=T + "/none")
sys.path.insert(0, str(Path(__file__).parent))
import pushwalk as w

OUT, red = Path(T), 0


def server():
    ctx = ssl.create_default_context(cafile=os.environ["CA_CERT_PATH"]); ctx.check_hostname = False
    return json.load(urllib.request.urlopen(urllib.request.Request(f"https://127.0.0.1:{os.environ['HTTPS_PORT']}/__fixture/state", headers={"Host": "avibe.bot"}), context=ctx, timeout=10))["stats"]["codeRequests"]


def shot(name): (OUT / f"k-{name}.png").write_bytes(subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True).stdout)


def keyboard_top(height):
    """The upper edge of the keyboard's window, from the system."""
    found = re.findall(r"InsetsSource[^\n]*type=ime[^\n]*frame=\[\d+,(\d+)\]\[\d+,\d+\][^\n]*visible=true", w.adb("shell", "dumpsys", "window"))
    return int(found[0]) if found else height


def reach(words, edge):
    """Scrolls until the thing stands wholly above the edge, as a person would, and presses it."""
    for _ in range(6):
        node = w.find(words); place = list(map(int, re.findall(r"\d+", node["bounds"]))) if node else None
        print(f"  [{NAME}] visible down to {edge}, {words!r} at {place}", flush=True)
        if place and place[3] <= edge and place[3] - place[1] > 40: w.press(node); return True
        w.adb("shell", "input", "swipe", str(WIDTH // 2), str(int(edge * .8)), str(WIDTH // 2), str(int(edge * .35)), "300"); time.sleep(1.5)
    return False


def typed(name):
    w.adb("shell", "pm", "clear", w.PACKAGE); w.start()
    w.first_page(); reach("Continue with email", HEIGHT - 60); w.press(w.wait("", 30, "x", "EditText")); w.write("normal@example.test"); time.sleep(1)
    assert "mInputShown=true" in w.adb("shell", "dumpsys", "input_method"), "no keyboard"
    shot(name + "-1-typed")


for name, size, density in (("usual", (1080, 2400), 420), ("small", (720, 1280), 320)):
    w.adb("shell", "wm", "size", "{}x{}".format(*size)); w.adb("shell", "wm", "density", str(density)); time.sleep(4)
    NAME, (WIDTH, HEIGHT) = name, size
    for way in ("arrow", "scroll"):
        try:
            typed(f"{name}-{way}"); before, top = server(), keyboard_top(size[1])
            if way == "arrow":
                # The round key at the lower right of the keyboard.
                w.adb("shell", "input", "tap", str(int(size[0] * .92)), str(int(top + (size[1] - top) * .745)))
            else:
                reach("^Send verification code$", top)
            time.sleep(2); shot(f"{name}-{way}-2-after"); time.sleep(6); came = server() - before
        except Exception as error:  # noqa: BLE001
            came = 0; print(f"  {error!r}")
        red += came != 1; print(f"{'ok  ' if came == 1 else 'BAD '} {name} screen, by {way}: {came} request(s) for a code at the server", flush=True); shot(f"{name}-{way}-3")
w.adb("shell", "wm", "size", "reset"); w.adb("shell", "wm", "density", "reset")
print(f"=== keyboard: {red} bad ==="); sys.exit(bool(red))
