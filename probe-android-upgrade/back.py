#!/usr/bin/env python3
"""Back from the Workbench to the list, Dark on a light phone: every frame, no bright one."""
import glob
import json
import os
import subprocess
import time

from doubletap import fresh_workbench, sign_in
from theme import choose, luma, phone
from walk import ARTIFACTS, adb, assert_app_healthy, screenshot

adb("shell", "settings", "put", "global", "hide_error_dialogs", "1")
phone("no")
sign_in()
choose("Dark")
seen = {}
for turn in range(1, 6):
    fresh_workbench()
    name = f"back-{turn}"
    recorder = subprocess.Popen(["adb", "shell", "screenrecord", "--time-limit", "10", "--bit-rate", "12000000", "/sdcard/back.mp4"])
    time.sleep(3)
    adb("shell", "input", "keyevent", "KEYCODE_BACK")
    recorder.wait(40)
    time.sleep(1)
    screenshot(f"{name}-after.png")
    adb("pull", "/sdcard/back.mp4", str(ARTIFACTS / f"{name}.mp4"))
    frames = ARTIFACTS / f"{name}-frames"
    frames.mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(ARTIFACTS / f"{name}.mp4"), "-vsync", "0", "-vf", "scale=270:-2",
                    str(frames / "%04d.png")], check=True)
    series = [round(luma(path)) for path in sorted(glob.glob(f"{frames}/*.png"))]
    seen[name] = series
    print(f"[back] {name}: {len(series)} frames, {series}", flush=True)
assert_app_healthy()
(ARTIFACTS / "back.json").write_text(json.dumps(seen))
bright = [name for name, series in seen.items() if max(series) > 90]
print(f"=== DONE bright: {bright} ===", flush=True)
assert os.environ["EXPECT"] == "report" or not bright
