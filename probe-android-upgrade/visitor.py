#!/usr/bin/env python3
"""A visitor's way: open the website's link in the phone's browser, download, allow, install, open."""
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

OUT, URL, PACKAGE = Path(sys.argv[1]), sys.argv[2], "bot.avibe.android"
# In this order: what a person would press next. Never anything that turns a protection off for good.
NEXT = ["Use without an account", "Accept & continue", "No thanks", "Got it", "Download anyway", "Keep", "Download again", "Download",
        "Allow from this source", "Settings", "Install anyway", "Install without scanning", "More details", "Install", "Update", "Open", "Open file"]


def adb(*args: str, binary: bool = False):
    return subprocess.run(["adb", *args], capture_output=True, text=not binary, timeout=60).stdout


def nodes() -> list[tuple[str, str, str]]:
    adb("shell", "uiautomator", "dump", "/sdcard/ui.xml")
    try:
        root = ET.fromstring(adb("exec-out", "cat", "/sdcard/ui.xml"))
    except ET.ParseError:
        return []
    return [(n.get("text") or n.get("content-desc") or "", n.get("bounds"), n.get("package")) for n in root.iter("node")]


def installed() -> str:
    found = re.search(r"versionName=(\S+)", adb("shell", "dumpsys", "package", PACKAGE))
    return found.group(1) if found else ""


def shot(name: str) -> None:
    (OUT / f"{name}.png").write_bytes(adb("exec-out", "screencap", "-p", binary=True))


def main() -> None:
    adb("shell", "pm", "grant", "com.android.chrome", "android.permission.POST_NOTIFICATIONS")
    adb("shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", URL, "com.android.chrome")
    last, same = "", 0
    for step in range(60):
        time.sleep(4)
        if version := installed():
            print(f"[installed] {version} after {step} looks", flush=True)
            break
        seen = [n for n in nodes() if n[0] and n[1] != "[0,0][0,0]"]
        words = " | ".join(t for t, _, _ in seen)[:420]
        same = same + 1 if words == last else 0
        if words != last:
            shot(f"{step:02d}")
            print(f"[screen {step:02d}] {words}", flush=True)
        last = words
        choice = next((n for want in NEXT for n in seen if n[0].strip().lower() == want.lower()), None)
        if "Allow from this source" in words and same >= 1:
            adb("shell", "input", "keyevent", "KEYCODE_BACK")
            print("[back] after allowing", flush=True)
        elif choice:
            a, b, c, d = map(int, re.findall(r"\d+", choice[1]))
            print(f"[tap] {choice[0]}", flush=True)
            adb("shell", "input", "tap", str((a + c) // 2), str((b + d) // 2))
        elif same == 4:
            # The finished download waits in the notifications.
            adb("shell", "cmd", "statusbar", "expand-notifications")
            time.sleep(2)
            shot(f"{step:02d}-notifications")
            done = next((n for n in nodes() if re.search(r"Avibe_android|Download complete", n[0])), None)
            print(f"[notifications] {done}", flush=True)
            if done:
                a, b, c, d = map(int, re.findall(r"\d+", done[1]))
                adb("shell", "input", "tap", str((a + c) // 2), str((b + d) // 2))
            else:
                adb("shell", "cmd", "statusbar", "collapse")
    version = installed()
    assert version, "Not installed"
    path = adb("shell", "pm", "path", PACKAGE).strip().removeprefix("package:")
    print("[file on the phone]", adb("shell", "sha256sum", path).split()[0], flush=True)
    adb("shell", "am", "start", "-W", "-n", f"{PACKAGE}/bot.avibe.android.MainActivity")
    time.sleep(12)
    shot("app")
    words = " | ".join(t for t, _, _ in nodes() if t)
    print(f"[app] {words[:300]}", flush=True)
    print(f"=== DONE {version} ===", flush=True)


main()
