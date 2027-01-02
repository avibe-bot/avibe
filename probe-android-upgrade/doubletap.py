#!/usr/bin/env python3
"""Two quick real touches on the account avatar: does the page sign out?"""
import json
import struct
import time

from PIL import Image, ImageChops, ImageStat

from walk import (ACTIVITY, ARTIFACTS, OLD_APK, PACKAGE, adb, all_nodes, assert_app_healthy, bounds_center, dump_ui,
                  find_node, fixture_state, screenshot, tap_node, type_text, visible_texts, wait_for_node)

EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
GAPS = [0.0, 0.03]
TRIES = 20


def sign_in() -> None:
    adb("install", str(OLD_APK), timeout=240)
    button = None
    for launch in range(5):
        # Now and then uiautomator sees an empty WebView; a fresh start of the App cures it.
        adb("shell", "am", "force-stop", PACKAGE)
        adb("shell", "am", "start", "-W", "-n", ACTIVITY)
        deadline = time.monotonic() + 40
        while button is None and time.monotonic() < deadline:
            root = dump_ui()
            button = find_node(root, text_contains="Continue with email")
            if covering := find_node(root, text="Close app"):
                tap_node(covering, "a system box over the App")
            if button is None and (retry := find_node(root, text="Retry")):
                tap_node(retry, "Retry")
            time.sleep(1)
        if button is not None:
            break
        screenshot(f"no-sign-in-{launch}.png")
        print(f"[kit] launch {launch}: no sign-in seen: {visible_texts(root)[:10]}", flush=True)
    assert button is not None, "The sign-in page never showed"
    tap_node(button, "Continue with email")
    tap_node(wait_for_node("email", 30, cls="EditText")[1], "email")
    time.sleep(0.8)
    type_text("normal@example.test")
    tap_node(wait_for_node("password mode", 30, text_contains="Sign in with password")[1], "password mode")
    time.sleep(1.5)
    tap_node([n for n in all_nodes(dump_ui()) if "EditText" in n["class"] and n["bounds"] != "[0,0][0,0]"][-1], "password")
    time.sleep(0.8)
    type_text("fixture-password")
    tap_node(wait_for_node("Sign in", 30, text="Sign in")[1], "Sign in")
    tap_node(wait_for_node("instance", 45, text_contains="Personal workstation")[1], "instance")
    wait_for_node("Workbench", 60, text_contains="current instance")
    time.sleep(3)


def event(kind: int, code: int, value: int) -> bytes:
    return struct.pack("<qqHHi", 0, 0, kind, code, value)


def prepare_touch(x: int, y: int) -> None:
    """Write one touch as raw input events; the gap between two is then set by the device, not by adb."""
    tx, ty = x * 32767 // 1080, y * 32767 // 2400
    down = b"".join([event(EV_ABS, 0x2F, 0), event(EV_ABS, 0x39, 7), event(EV_ABS, 0x35, tx), event(EV_ABS, 0x36, ty),
                     event(EV_ABS, 0x3A, 512), event(EV_KEY, 0x14A, 1), event(EV_SYN, 0, 0)])
    up = b"".join([event(EV_ABS, 0x2F, 0), event(EV_ABS, 0x39, -1), event(EV_KEY, 0x14A, 0), event(EV_SYN, 0, 0)])
    (ARTIFACTS / "down.bin").write_bytes(down)
    (ARTIFACTS / "up.bin").write_bytes(up)
    for name in ("down.bin", "up.bin"):
        adb("push", str(ARTIFACTS / name), f"/data/local/tmp/{name}")


def touch_device() -> str:
    device = ""
    for line in adb("shell", "getevent", "-pl").stdout.splitlines():
        if line.startswith("add device"):
            device = line.split(": ", 1)[1].strip()
        elif "name:" in line and "multi_touch_1\"" in line:
            return device
    raise AssertionError("no touch device")


def taps(device: str, gaps: list[float]) -> None:
    one = f"cat /data/local/tmp/down.bin > {device}; sleep 0.03; cat /data/local/tmp/up.bin > {device}"
    adb("shell", "; ".join([one] + [f"sleep {gap}; {one}" for gap in gaps]))


def picture(name: str) -> Image.Image:
    """The page without the status bar, small: enough to tell the account from the Workbench."""
    return Image.open(screenshot(name)).convert("L").crop((0, 260, 1080, 2000)).resize((54, 87))


def distance(a: Image.Image, b: Image.Image) -> float:
    return ImageStat.Stat(ImageChops.difference(a, b)).mean[0]


def stats() -> dict:
    return fixture_state()["stats"]


def fresh_workbench() -> None:
    """A new start of the App, still signed in. The server says when the page is there, not the screen reader."""
    for _ in range(4):
        before = stats()["authenticatedInstanceReads"]
        adb("shell", "am", "force-stop", PACKAGE)
        adb("shell", "am", "start", "-W", "-n", ACTIVITY)
        deadline = time.monotonic() + 25
        while stats()["authenticatedInstanceReads"] == before and time.monotonic() < deadline:
            time.sleep(0.5)
        if stats()["authenticatedInstanceReads"] > before:
            time.sleep(5)
            return
        # The known crash on a cold start, a matter of its own: start again.
        print("[cold start] the page did not come; starting again", flush=True)
    raise AssertionError("The page did not load four times")


def main() -> None:
    sign_in()
    avatar = find_node(dump_ui(), text_contains="Account and Avibes")
    assert avatar is not None, visible_texts(dump_ui())[:40]
    prepare_touch(*bounds_center(avatar["bounds"]))
    device = touch_device()
    fresh_workbench()
    workbench = picture("reference-workbench.png")
    taps(device, [])
    time.sleep(3)
    account = picture("reference-account.png")
    apart = distance(workbench, account)
    print(f"[touch] {device} avatar {avatar['bounds']}; the two pictures differ by {apart:.1f}", flush=True)
    assert apart > 3, "One touch opened nothing"
    assert stats()["instanceSignOuts"] == 0, "One touch already signs out"
    results = {}
    for gap in GAPS:
        signed_out = opened = 0
        for attempt in range(TRIES):
            fresh_workbench()
            before = stats()["instanceSignOuts"]
            taps(device, [gap])
            time.sleep(3)
            out = stats()["instanceSignOuts"] > before
            shot = picture("last.png")
            shown = distance(shot, account) < distance(shot, workbench)
            signed_out += out
            opened += shown
            if out and not (ARTIFACTS / "signed-out.png").exists():
                (ARTIFACTS / "signed-out.png").write_bytes((ARTIFACTS / "last.png").read_bytes())
            if not shown:
                (ARTIFACTS / f"not-open-{gap}-{attempt}.png").write_bytes((ARTIFACTS / "last.png").read_bytes())
        results[gap] = {"signed_out": signed_out, "account_open": opened}
        print(f"[double tap] gap {int(gap * 1000)} ms: {signed_out} of {TRIES} signed out, account open after {opened}", flush=True)
    (ARTIFACTS / "double-tap.json").write_text(json.dumps(results))
    print(f"=== DONE {results} ===", flush=True)


if __name__ == "__main__":
    main()
