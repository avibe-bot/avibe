#!/usr/bin/env python3
"""Push on Android from end to end: real account, real relay, real Google, an emulator.

The log of this run is public. So nothing of a page, a mail or the account is ever printed: every line that leaves
is one of this file's own sentences, with counts and times only. No picture and no dump leaves the machine.

A message of this walk reads "PUSHWALK <number> <seconds since 1970, when it was sent>".
"""
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from box import KEY, Stop, account, box_head, code, say, word

PACKAGE = "bot.avibe.android"
ACTIVITY = f"{PACKAGE}/.MainActivity"
CURRENT, OLDER = os.environ["WALK_CURRENT"], os.environ.get("WALK_OLDER", "")
CODES_MAX = int(os.environ["WALK_CODES"])
SIGNALS = Path(os.environ["WALK_SIGNALS"])
results: list[tuple[bool, str]] = []
codes_asked = 0


def check(ok: bool, text: str) -> None:
    results.append((bool(ok), text))
    say(("ok   " if ok else "BAD  ") + text)


def ready(name: str, text: str) -> None:
    """A log is read only once its run has ended, a step's state at once: a step of the workflow ends with this file."""
    say(f"READY {name}: {text}")
    (SIGNALS / name).touch()


def adb(*args: str, stdin: str | None = None, timeout: int = 60) -> str:
    done = subprocess.run(["adb", *args], input=stdin, capture_output=True, text=True, errors="replace", timeout=timeout)
    return done.stdout


# --- the page, read on the machine only ---------------------------------------------------------------------------
def nodes() -> list[dict]:
    for _ in range(4):
        adb("shell", "rm", "-f", "/data/local/tmp/ui.xml")
        adb("shell", "uiautomator", "dump", "/data/local/tmp/ui.xml", timeout=40)
        text = adb("exec-out", "cat", "/data/local/tmp/ui.xml").strip()
        try:
            seen = [dict(node.attrib) for node in ET.fromstring(text).iter("node")]
        except ET.ParseError:
            time.sleep(1)
            continue
        # The emulator's own launcher sometimes stops answering right after the boot, and its box covers the App.
        title = next((n["text"] for n in seen if re.search("(isn.t responding|keeps stopping|has stopped)$", n.get("text", ""))), "")
        if not title:
            return seen
        if title.startswith("Avibe"):
            raise Stop("the App itself stopped or does not answer")
        say("a box of another program lay over the App and is closed")
        for node in seen:
            if node.get("text") == "Close app":
                press(node)
    return []


def find(pattern: str, kind: str = "") -> dict | None:
    for node in nodes():
        words = f"{node.get('text', '')}\n{node.get('content-desc', '')}"
        if re.search(pattern, words, re.M) and kind in node.get("class", "") and node.get("bounds") != "[0,0][0,0]":
            return node
    return None


def wait(pattern: str, seconds: int, what: str, kind: str = "") -> dict:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if node := find(pattern, kind):
            return node
        time.sleep(1)
    raise Stop(f"not there after {seconds} s: {what}")


def press(node: dict) -> None:
    left, top, right, bottom = map(int, re.findall(r"\d+", node["bounds"]))
    adb("shell", "input", "tap", str((left + right) // 2), str((top + bottom) // 2))
    time.sleep(1)


def write(text: str) -> None:
    """Through the shell's own input: never an argument of a program on this machine."""
    assert re.fullmatch(r"[A-Za-z0-9@.+-]+", text)
    adb("shell", stdin=f"input text '{text}'\n")
    time.sleep(1)


# --- the App ------------------------------------------------------------------------------------------------------
def start() -> None:
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb("shell", "wm", "dismiss-keyguard")
    adb("shell", "am", "start", "-W", "-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER", "-n", ACTIVITY)


def first_page() -> dict:
    """The button that begins. Now and then uiautomator sees an empty WebView, and a fresh start of the App cures it;
    each such start is counted. A picture is kept in a dry run only, which knows no account."""
    for attempt in range(1, 5):
        end = time.monotonic() + 45
        while time.monotonic() < end:
            if button := find("Continue with email"):
                if attempt > 1:
                    say(f"the first page was seen only at start {attempt}")
                return button
            time.sleep(1)
        front = re.search(rf"ResumedActivity.*{re.escape(PACKAGE)}", adb("shell", "dumpsys", "activity", "activities"))
        say(f"start {attempt}: no first page; {len(nodes())} nodes seen, the App is {'' if front else 'NOT '}in front")
        if sys.argv[1] in ("dry", "first"):
            with open(Path(os.environ["RUNNER_TEMP"]) / "pictures" / f"start-{attempt}.png", "wb") as picture:
                subprocess.run(["adb", "exec-out", "screencap", "-p"], stdout=picture, timeout=60)
        adb("shell", "am", "force-stop", PACKAGE)
        start()
    raise Stop("the first page did not show at four starts")


def sign_in(address: str) -> None:
    global codes_asked
    if codes_asked >= CODES_MAX:
        raise Stop("the codes agreed for this run are used")
    press(first_page())
    press(wait("", 30, "the field for the address", "EditText"))
    write(address)
    button = wait("^Send verification code$", 30, "the button that sends the code")
    if (before := box_head()) is None:
        raise Stop("the box cannot be read, so no code is asked for")
    codes_asked += 1
    say(f"asks for code {codes_asked} of at most {CODES_MAX}")
    press(button)
    press(wait("", 60, "the field for the code", "EditText"))
    ready(f"code{codes_asked}", "the field for the code is there")
    write(code(codes_asked, before))
    if button := find("^Verify and sign in$"):
        press(button)
    wait(re.escape(CURRENT), 90, "the list with the Avibe of this walk")
    check(True, f"signed in with code {codes_asked}")


def open_avibe(name: str, what: str) -> None:
    press(wait(re.escape(name), 60, f"{what} in the list"))
    wait("current instance|^Inbox$", 90, f"{what}, opened")
    time.sleep(8)


def switch_to(name: str, what: str) -> None:
    press(wait("current instance", 60, "the name of the Avibe at the top"))
    open_avibe(name, what)


def notification_settings() -> None:
    press(wait("^Apps$", 60, "the tab Apps"))
    press(wait("^Settings$", 30, "Settings"))
    press(wait("^Notifications$", 30, "Notifications in the settings"))
    for _ in range(4):
        if find("^(Turn on notifications|Enable notifications|Notifications on)$"):
            return
        adb("shell", "input", "swipe", "540", "1700", "540", "700", "400")
        time.sleep(1)
    raise Stop("the switch of this phone is not on the page")


def turned_on() -> None:
    notification_settings()
    if button := find("^(Turn on notifications|Enable notifications)$"):
        press(button)
        if allow := find("^Allow$"):
            press(allow)
    wait("^Notifications on$", 60, "the page says that notifications are on")
    end = time.monotonic() + 60
    while (limit := find("Notifications stop once|notifications stop once")) and time.monotonic() < end:
        time.sleep(3)
    check(not limit, "the settings say on, and no limit beside it")


def closed_by_the_system() -> None:
    """As Android does it with an App in the background, and the screen goes dark."""
    adb("shell", "input", "keyevent", "KEYCODE_HOME")
    time.sleep(3)
    adb("shell", "input", "keyevent", "KEYCODE_SLEEP")
    time.sleep(2)
    adb("shell", "am", "kill", PACKAGE)
    time.sleep(2)
    if adb("shell", "pidof", PACKAGE).strip():
        raise Stop("the App still runs after the system was asked to close it")


def shown(package: str = PACKAGE) -> dict[int, tuple[float, int]]:
    """Number of the message -> (seconds since 1970 when it was sent, how many notifications carry it)."""
    dump = adb("shell", "dumpsys", "notification", "--noredact", timeout=60)
    dump = dump.split("Notification List:", 1)[-1].split("Snoozed notifications", 1)[0]
    found: dict[int, tuple[float, int]] = {}
    for record in dump.split("NotificationRecord(")[1:]:
        if f"pkg={package} " not in record:
            continue
        if text := re.search(r"android\.text=\S+ \(PUSHWALK (\d+) (\d+)", record):
            number = int(text[1])
            found[number] = (float(text[2]), found.get(number, (0, 0))[1] + 1)
    return found


def rings(numbers: list[int], minutes: int, what: str, close_between: bool = True) -> None:
    seen: dict[int, float] = {}
    twice: set[int] = set()
    end = time.monotonic() + minutes * 60
    while len(seen) < len(numbers) and time.monotonic() < end:
        for number, (sent, count) in shown().items():
            if count > 1:
                twice.add(number)
            if number in numbers and number not in seen:
                seen[number] = time.time() - sent
                say(f"message {number} is there, {seen[number]:.1f} s after it was sent")
                if close_between:
                    adb("shell", "am", "kill", PACKAGE)
        time.sleep(0.5)
    times = sorted(seen.values())
    middle = f", half of them within {times[len(times) // 2]:.1f} s, the last {times[-1]:.1f} s" if times else ""
    check(len(seen) == len(numbers), f"{what}: {len(seen)} of {len(numbers)} shown{middle}")
    check(not twice, f"{what}: none shown twice")


def tap(number: int) -> None:
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb("shell", "wm", "dismiss-keyguard")
    time.sleep(1)
    adb("shell", "cmd", "statusbar", "expand-notifications")
    press(wait(rf"PUSHWALK {number} ", 30, f"message {number} in the notifications"))


def leads_to(number: int, what: str) -> None:
    tap(number)
    time.sleep(6)
    there = wait(rf"PUSHWALK {number} ", 90, f"{what}: the conversation with message {number}")
    front = adb("shell", "dumpsys", "activity", "activities")
    check(bool(there) and bool(re.search(rf"ResumedActivity.*{re.escape(PACKAGE)}", front)), f"{what}: the tap leads to the conversation")
    end = time.monotonic() + 60
    while shown() and time.monotonic() < end:
        time.sleep(3)
    check(not shown(), f"{what}: once read, its notifications are gone")


def sign_out() -> None:
    press(wait("Account and Avibes", 60, "the picture of the account"))
    press(wait("^Sign out on this device$", 30, "the button to sign out"))
    time.sleep(2)
    if sure := find("^Sign out$"):
        press(sure)
    wait("Continue with email", 90, "the first page after signing out")


def whole() -> None:
    address = account()
    ready("address", "the sealed address was opened")
    start()
    sign_in(address)
    open_avibe(CURRENT, "the current Avibe")
    turned_on()
    closed_by_the_system()
    ready("1-10", "the App is closed, the screen is off")
    rings(list(range(1, 11)), 20, "ten messages with the App closed")
    leads_to(10, "App closed")

    closed_by_the_system()
    ready("11", "message 10 was read, now it changes")
    rings([11], 15, "a message that changed after it was read")

    if OLDER:
        start()
        switch_to(OLDER, "the older Avibe")
        closed_by_the_system()
        ready("21-23", "from the older Avibe")
        rings([21, 22, 23], 15, "an Avibe that is not updated")
        leads_to(23, "an Avibe that is not updated")

    start()
    switch_to(CURRENT, "the current Avibe")
    sign_out()
    sign_in(address)
    open_avibe(CURRENT, "the current Avibe")
    closed_by_the_system()
    ready("31", "signed out and in again, nothing pressed in the settings")
    rings([31], 15, "after signing in again")

    adb("shell", "am", "force-stop", PACKAGE)
    ready("41", "ended by force in Android's settings")
    word("sent41", 15)
    time.sleep(60)
    check(41 not in shown(), "ended by force: Android holds the message back")
    start()
    end = time.monotonic() + 90
    while 41 not in shown() and time.monotonic() < end:
        time.sleep(3)
    say(f"after the App was opened again the message {'came' if 41 in shown() else 'did not come as a notification'}")


def rehearsal() -> None:
    """Up to the code, which is a made-up one: the box, the key, the field, and the page's refusal."""
    address = account()
    ready("address", "the sealed address was opened")
    start()
    try:
        sign_in(address)
    except Stop:
        check(bool(find("Invalid or expired code")), "the sealed code was opened and typed, and the page refused it")


def dry() -> None:
    """Sends no mail: the phone, the first page, the field, the button, the box."""
    address = account()
    ready("address", "the sealed address was opened")
    start()
    press(first_page())
    press(wait("", 30, "the field for the address", "EditText"))
    write(address)
    check(bool(find("nobody@example", "EditText")), "the address stands in its field")
    check(bool(find("^Send verification code$")), "the button that sends the code is there, and is not pressed")
    check(shown() == {}, "no notification of the App before anything")
    closed_by_the_system()
    check(True, "the App can be closed as the system does it")
    word("go", 10)
    sent = int(time.time())
    adb("shell", stdin=f"cmd notification post -t Partner walk 'PUSHWALK 7 {sent}'\n")
    time.sleep(3)
    check(shown("com.android.shell") == {7: (float(sent), 1)}, "a notification is found and counted by its number")
    before = box_head()
    ready("code1", "for a made-up code, and no mail was asked for")
    check(bool(code(1, before)), "a sealed code that came after the question was opened")


def first() -> None:
    """No account: twelve times a phone on which the App was never open. How often does the first page not show?"""
    for turn in range(1, 13):
        began = time.monotonic()
        start()
        first_page()
        check(True, f"{turn}: the first page, {time.monotonic() - began:.0f} s after the start")
        adb("shell", "pm", "clear", PACKAGE)


def main() -> int:
    try:
        {"whole": whole, "rehearsal": rehearsal, "dry": dry, "first": first}[sys.argv[1]]()
    except Stop as stop:
        check(False, str(stop))
    except Exception as error:  # noqa: BLE001  # Its text may hold a piece of a page.
        check(False, f"the walk broke: {type(error).__name__}")
    finally:
        KEY.unlink(missing_ok=True)
        (SIGNALS / "end").touch()
    bad = [text for ok, text in results if not ok]
    say(f"=== {len(results) - len(bad)} good, {len(bad)} bad ===")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
