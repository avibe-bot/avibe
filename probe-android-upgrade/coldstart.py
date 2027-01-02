#!/usr/bin/env python3
"""How often does a signed-in App crash while it opens?"""
import json
import os
import time

from doubletap import sign_in, stats
from walk import ACTIVITY, ARTIFACTS, PACKAGE, adb, screenshot

STARTS = 50 if os.environ.get("VARIANT") == "forced" else 250
# These two never load the Avibe on a cold start: wait for the account instead, then a little longer.
NO_PAGE = os.environ.get("VARIANT") in ("stay", "close-only")
READS = "authenticatedMobileReads" if NO_PAGE else "authenticatedInstanceReads"


def crashes() -> list[str]:
    log = adb("logcat", "-d", "-b", "crash", timeout=60).stdout.splitlines()
    return [line for line in log if f">>> {PACKAGE}" in line or f"Process: {PACKAGE}" in line]


def main() -> None:
    print(adb("shell", "dumpsys", "webviewupdate").stdout.split("Current WebView package", 1)[1].splitlines()[0], flush=True)
    sign_in()
    adb("logcat", "-c", check=False)
    crashed, missing, took = 0, 0, []
    for number in range(STARTS):
        seen = len(crashes())
        before = stats()[READS]
        adb("shell", "am", "force-stop", PACKAGE)
        begun = time.monotonic()
        adb("shell", "am", "start", "-W", "-n", ACTIVITY)
        while stats()[READS] == before and time.monotonic() - begun < 12 and len(crashes()) == seen:
            time.sleep(0.3)
        if stats()[READS] > before:
            took.append(round(time.monotonic() - begun, 1))
        else:
            missing += 1
        time.sleep(3 if NO_PAGE else 1.5)
        if len(crashes()) > seen:
            crashed += 1
            print(f"[crash] start {number}: {crashes()[-1][-110:]}", flush=True)
        elif stats()[READS] == before:
            screenshot(f"no-page-{number}.png")
        if number % 25 == 24:
            print(f"[count] {number + 1} starts, {crashed} crashed, {missing} without a page", flush=True)
    sent = adb("logcat", "-d", "-s", "AvibeProbe:I", timeout=60).stdout.count("first message \"sent\"")
    print(f"[probe] first message sent while closing: {sent}", flush=True)
    took.sort()
    print(f"=== DONE {json.dumps({'starts': STARTS, 'crashed': crashed, 'without_page': missing, 'median_s': took[len(took) // 2]})} ===", flush=True)
    (ARTIFACTS / "backtrace.txt").write_text("\n".join(
        line for line in adb("logcat", "-d", "-b", "crash", timeout=60).stdout.splitlines() if " #" in line or "signal" in line))


if __name__ == "__main__":
    main()
