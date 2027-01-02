#!/usr/bin/env python3
"""A start that fails because the App cannot save anything: an update of WebView does not help there."""
import os
import time

from walk import ACTIVITY, OLD_APK, PACKAGE, adb, dump_ui, screenshot, visible_texts

adb("install", str(OLD_APK), timeout=240)
home = f"/data/data/{PACKAGE}/shared_prefs"
adb("shell", f"rm -rf {home}; mkdir {home}; chown root:root {home}; chmod 700 {home}")
for language, wanted in (("en-US", "Avibe could not open. Close it completely, then open it again."), ("zh-CN", "Avibe 没能打开。请把它完全关掉，再打开一次。")):
    adb("shell", "cmd", "locale", "set-app-locales", PACKAGE, "--locales", language)
    adb("shell", "am", "force-stop", PACKAGE)
    adb("shell", "am", "start", "-W", "-n", ACTIVITY)
    time.sleep(8)
    seen = visible_texts(dump_ui())
    screenshot(f"failed-start-{language}.png")
    print(f"[words] {language}: {seen}", flush=True)
    if os.environ["EXPECT"] == "hold":
        assert wanted in seen and not any(text in ("Update", "去更新") for text in seen)
adb("shell", f"rm -rf {home}")
adb("shell", "am", "force-stop", PACKAGE)
adb("shell", "am", "start", "-W", "-n", ACTIVITY)
time.sleep(15)
seen = visible_texts(dump_ui())
screenshot("after-closing.png")
print(f"[words] closed and opened again: {seen[:8]}", flush=True)
print("=== DONE ===", flush=True)
