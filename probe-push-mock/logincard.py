#!/usr/bin/env python3
"""avibe.bot's real sign-in card inside the App's Avibe window: the links to the terms and the privacy page, and the way back.
The account is made up; the card and both pages are the live ones, passed through by the made-up server. Nothing is sent there but GETs.
logincard.py   for OLD_APK (the public package) and NEW_APK."""
import os, re, ssl, subprocess, sys, time, urllib.request
from pathlib import Path
sys.argv = ["pushwalk.py", "rehearsal"]; T = os.environ["WALK_ARTIFACTS"]
os.environ.update(WALK_CURRENT="Personal workstation", WALK_CODES="9", WALK_SIGNALS=T, WALK_BOX="none", WALK_KEY=T + "/none")
sys.path.insert(0, str(Path(__file__).parent))
import box
import pushwalk as w
box.box_head = lambda: "made up"; w.code = lambda request: "654321"
OUT = Path(T); ADDRESS = "somebody@example.test"


def tell(path):
    ctx = ssl.create_default_context(cafile=os.environ["CA_CERT_PATH"]); ctx.check_hostname = False
    urllib.request.urlopen(urllib.request.Request(f"https://127.0.0.1:{os.environ['HTTPS_PORT']}{path}", headers={"Host": "avibe.bot"}), context=ctx, timeout=10).read()


def shot(name): (OUT / f"c-{name}.png").write_bytes(subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True).stdout)
def front(): return (re.findall(r"ResumedActivity.*?([\w.]+)/", w.adb("shell", "dumpsys", "activity", "activities")) or [""])[0]
def words(): return " | ".join(x for n in w.nodes() for x in (n.get("text"), n.get("content-desc")) if x)
def address(): return next((n.get("text") for n in w.nodes() if "EditText" in n.get("class", "")), None)


for which, apk in (("public", os.environ["OLD_APK"]), ("new", os.environ["NEW_APK"])):
    subprocess.run(["adb", "uninstall", w.PACKAGE], capture_output=True); subprocess.run(["adb", "install", apk], check=True, timeout=240)
    version = re.search(r"versionName=(\S+)", w.adb("shell", "dumpsys", "package", w.PACKAGE))[1]
    for link, title in (("Terms of Use", "terms"), ("Privacy Policy", "privacy")):
        name = f"{version}-{title}"
        try:
            w.adb("shell", "pm", "clear", w.PACKAGE); box.Request.asked = 0; tell("/__fixture/login-card?on=0")
            w.start(); w.sign_in("normal@example.test"); tell("/__fixture/login-card?on=1")
            w.press(w.wait("Personal workstation", 60, "the list")); w.wait(f"^{link}$", 60, "the card with its link"); time.sleep(2); shot(f"{name}-1-card")
            field = w.wait("", 20, "the field", "EditText"); w.press(field); w.write(ADDRESS); w.hide_keyboard()
            print(f"[{name}] typed: {address()}"); w.press(w.wait(f"^{link}$", 20, "the link")); time.sleep(9)
            for _ in range(5):
                first = w.find("^(Use without an account|No thanks|Got it|Accept & continue)$")
                if not first: break
                w.press(first); time.sleep(3)
            shot(f"{name}-2-page"); print(f"[{name}] in front: {front()}; on the page: {words()[:260]}")
            w.adb("shell", "input", "keyevent", "KEYCODE_BACK"); time.sleep(4); shot(f"{name}-3-back")
            print(f"[{name}] after Back: in front {front()}; the address in its field: {address()!r}; on the page: {words()[:200]}")
        except w.Stop as stop:
            shot(f"{name}-stop"); print(f"[{name}] STOPPED: {stop.sentence} {stop.numbers} {stop.about}; on the page: {words()[:400]}")
        sys.stdout.flush()
print("=== card looked at ===")
