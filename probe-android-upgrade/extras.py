#!/usr/bin/env python3
"""After the walk, on the same signed-in new App: a hundred cold starts, then twenty quick double taps on the avatar."""
import json
import time

from coldstart import crashes
from doubletap import (ACTIVITY, ARTIFACTS, PACKAGE, adb, bounds_center, distance, fresh_workbench, picture,
                       prepare_touch, stats, taps, touch_device, wait_for_node)

STARTS, TAPS = 100, 20


def main() -> None:
    adb("logcat", "-c", check=False)
    crashed = missing = 0
    for number in range(STARTS):
        seen, before = len(crashes()), stats()["authenticatedInstanceReads"]
        adb("shell", "am", "force-stop", PACKAGE)
        begun = time.monotonic()
        adb("shell", "am", "start", "-W", "-n", ACTIVITY)
        while stats()["authenticatedInstanceReads"] == before and time.monotonic() - begun < 15 and len(crashes()) == seen:
            time.sleep(0.3)
        missing += stats()["authenticatedInstanceReads"] == before
        time.sleep(1.5)
        crashed += len(crashes()) > seen
    print(f"[cold starts] {STARTS}: {crashed} crashed, {missing} without the page", flush=True)

    fresh_workbench()
    # The first look at a fresh page can come back empty: start again and keep looking.
    for attempt in range(4):
        try:
            _, avatar = wait_for_node("avatar", 25, text_contains="Account and Avibes")
            break
        except TimeoutError:
            fresh_workbench()
    else:
        raise AssertionError("No avatar seen in four starts")
    prepare_touch(*bounds_center(avatar["bounds"]))
    device = touch_device()
    fresh_workbench()
    workbench = picture("tap-workbench.png")
    taps(device, [])
    time.sleep(3)
    account = picture("tap-account.png")
    assert distance(workbench, account) > 3, "One touch opened nothing"
    signed_out = opened = 0
    for _ in range(TAPS):
        fresh_workbench()
        before = stats()["instanceSignOuts"]
        taps(device, [0.0])
        time.sleep(3)
        signed_out += stats()["instanceSignOuts"] > before
        shot = picture("tap-last.png")
        opened += distance(shot, account) < distance(shot, workbench)
    print(f"[double tap] {TAPS}: {signed_out} signed out, account open after {opened}", flush=True)
    result = {"cold_starts": STARTS, "crashed": crashed, "without_page": missing, "double_taps": TAPS, "signed_out": signed_out,
              "account_open": opened, "password_sign_ins": stats()["passwordSignIns"]}
    (ARTIFACTS / "extras.json").write_text(json.dumps(result))
    print(f"=== EXTRAS {json.dumps(result)} ===", flush=True)
    assert crashed == missing == signed_out == 0 and opened == TAPS and len(crashes()) == 0


if __name__ == "__main__":
    main()
