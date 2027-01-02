#!/usr/bin/env python3
"""The theme chosen in the Workbench, on every page of the App, also against the phone's own setting."""
import glob
import json
import os
import subprocess
import time

from PIL import Image, ImageStat

from doubletap import fresh_workbench, sign_in
from walk import (ACTIVITY, ARTIFACTS, PACKAGE, adb, assert_app_healthy, dump_ui, find_node, open_settings_general, screenshot,
                  swipe_up, tap_node, wait_for_node)

SEEN = {}


def luma(path) -> float:
    return ImageStat.Stat(Image.open(path).convert("L").resize((108, 240))).mean[0]


def look(name: str, dark: bool) -> None:
    value = luma(screenshot(f"{name}.png"))
    SEEN[name] = {"luma": round(value), "right": (value < 90) == dark}
    print(f"[look] {name}: luma {value:.0f}, {'dark' if dark else 'light'} wanted: {'right' if SEEN[name]['right'] else 'WRONG'}", flush=True)


def phone(mode: str) -> None:
    adb("shell", "cmd", "uimode", "night", mode)
    time.sleep(3)


def readable_workbench() -> None:
    """Right after a start the page often says nothing to the screen reader yet: wait for its tab bar, else start again."""
    for attempt in range(5):
        fresh_workbench()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            root = dump_ui()
            if any(find_node(root, **{kind: name}) for kind in ("text", "desc") for name in ("Apps", "Settings")):
                return
            time.sleep(2)
        screenshot(f"unreadable-{attempt}.png")
    raise AssertionError("The Workbench never became readable")


def choose(theme: str) -> None:
    readable_workbench()
    open_settings_general()
    for _ in range(5):
        node = find_node(dump_ui(), text=theme)
        if node is not None:
            break
        swipe_up()
        time.sleep(1)
    tap_node(wait_for_node(theme, 20, text=theme)[1], theme)
    time.sleep(2)
    fresh_workbench()


def tap(text: str) -> None:
    for _ in range(3):
        try:
            tap_node(wait_for_node(text, 25, text_contains=text)[1], text)
            time.sleep(4)
            return
        except TimeoutError:
            fresh_workbench()
    raise AssertionError(f"Not found: {text}")


def sheets(name: str, dark: bool) -> None:
    look(f"{name}-workbench", dark)
    tap("current instance")
    look(f"{name}-list", dark)
    fresh_workbench()
    tap("Account and Avibes")
    look(f"{name}-account", dark)
    fresh_workbench()


def cold_start(name: str, dark: bool) -> None:
    """Every frame from the touch on the icon until the Workbench stands."""
    adb("shell", "am", "force-stop", PACKAGE)
    adb("shell", "input", "keyevent", "KEYCODE_HOME")
    time.sleep(2)
    recorder = subprocess.Popen(["adb", "shell", "screenrecord", "--time-limit", "14", "--bit-rate", "12000000", "/sdcard/start.mp4"])
    time.sleep(2)
    adb("shell", "am", "start", "-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER", "-n", ACTIVITY)
    recorder.wait(40)
    time.sleep(1)
    adb("pull", "/sdcard/start.mp4", str(ARTIFACTS / f"{name}.mp4"))
    frames = ARTIFACTS / f"{name}-frames"
    frames.mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(ARTIFACTS / f"{name}.mp4"), "-vsync", "0", "-vf", "scale=270:-2",
                    str(frames / "%04d.png")], check=True)
    series = [round(luma(path)) for path in sorted(glob.glob(f"{frames}/*.png"))]
    shown = [series[0]]
    for value in series:
        if abs(value - shown[-1]) > 4:
            shown.append(value)
    print(f"[start] {name}: {len(series)} frames, brightness in turn {shown}", flush=True)
    # The launcher's wallpaper stands at about 79 before the touch; with Dark nothing may be brighter from then on.
    SEEN[name] = {"frames": len(series), "brightness": shown, "right": max(series) < 90 if dark else None}


def main() -> None:
    adb("shell", "settings", "put", "global", "hide_error_dialogs", "1")
    phone("no")
    sign_in()
    fresh_workbench()
    choose("Dark")
    sheets("dark-on-light-phone", True)
    for turn in range(1, 6):
        cold_start(f"start-dark-on-light-phone-{turn}", True)
    phone("yes")
    choose("Light")
    sheets("light-on-dark-phone", False)
    cold_start("start-light-on-dark-phone", False)
    choose("System")
    sheets("system-on-dark-phone", True)
    phone("no")
    fresh_workbench()
    sheets("system-on-light-phone", False)
    assert_app_healthy()
    (ARTIFACTS / "theme.json").write_text(json.dumps(SEEN, indent=1))
    wrong = [name for name, seen in SEEN.items() if seen["right"] is False]
    print(f"=== DONE wrong: {wrong} ===", flush=True)
    assert os.environ["EXPECT"] == "report" or not wrong


if __name__ == "__main__":
    main()
