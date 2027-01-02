#!/usr/bin/env python3
"""Push on Android from end to end: real account, real relay, real Google, an emulator.

The log of this run is public. So nothing of a page, a mail or the account is ever printed: every line that leaves
is put together by rows.py from this file's own literals, with counts and times only. No picture and no dump leaves the machine.

A message of this walk reads "PUSHWALK <number> <seconds since 1970, when it was sent>".
"""
import os
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import partner
from box import KEY, Pairing, Request, Stop, account, code, pairing, word
from rows import SUM, write as row

PACKAGE = "bot.avibe.android"
ACTIVITY = f"{PACKAGE}/.MainActivity"
posted_by = [PACKAGE]  # Whose notifications are counted. In a dry run a stand-in posts them.
LISTED = os.environ.get("WALK_CURRENT", "")  # In a rehearsal. In the walk itself the names come sealed, with the keys.
CODES_MAX = int(os.environ["WALK_CODES"])
SIGNALS = Path(os.environ["WALK_SIGNALS"])
results: list[bool] = []


def check(ok: bool, sentence: str, *numbers: float, about: str = "") -> None:
    results.append(bool(ok))
    row("ok" if ok else "BAD", sentence, *numbers, about=about)


def ready(name: str, sentence: str) -> None:
    """A log is read only once its run has ended, a step's state at once: a step of the workflow ends with this file."""
    row("READY", sentence, about=name)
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
        row("note", "a box of another program lay over the App and is closed")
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
    raise Stop("not there after {count} s", seconds, about=what)


def press(node: dict) -> None:
    left, top, right, bottom = map(int, re.findall(r"\d+", node["bounds"]))
    adb("shell", "input", "tap", str((left + right) // 2), str((top + bottom) // 2))
    time.sleep(1)


def write(text: str) -> None:
    """Through the shell's own input: never an argument of a program on this machine."""
    assert re.fullmatch(r"[A-Za-z0-9@.+-]+", text)
    adb("shell", stdin=f"input text '{text}'\n")
    time.sleep(1)


def hide_keyboard() -> None:
    """It covers the lower half of the page, and a press there would hit the keyboard."""
    for _ in range(3):
        if "mInputShown=true" not in adb("shell", "dumpsys", "input_method"):
            return
        adb("shell", "input", "keyevent", "KEYCODE_BACK")
        time.sleep(1)
    raise Stop("the keyboard does not go away")


# --- the App ------------------------------------------------------------------------------------------------------
def start() -> None:
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb("shell", "wm", "dismiss-keyguard")
    adb("shell", "am", "start", "-W", "-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER", "-n", ACTIVITY)


def picture(name: str) -> None:
    """Of a dry run only, which knows no account."""
    if sys.argv[1] in ("dry", "first"):
        with open(Path(os.environ["RUNNER_TEMP"]) / "pictures" / f"{name}.png", "wb") as file:
            subprocess.run(["adb", "exec-out", "screencap", "-p"], stdout=file, timeout=60)


def first_page() -> dict:
    """The button that begins. Now and then uiautomator sees an empty WebView, and a fresh start of the App cures it;
    each such start is counted. A picture is kept in a dry run only, which knows no account."""
    for attempt in range(1, 5):
        end = time.monotonic() + 45
        while time.monotonic() < end:
            if button := find("Continue with email"):
                if attempt > 1:
                    row("note", "the first page was seen only at start {count}", attempt)
                return button
            time.sleep(1)
        front = re.search(rf"ResumedActivity.*{re.escape(PACKAGE)}", adb("shell", "dumpsys", "activity", "activities"))
        row("note", "start {count}: no first page, the App is in front" if front else "start {count}: no first page, the App is NOT in front", attempt)
        picture(f"start-{attempt}")
        adb("shell", "am", "force-stop", PACKAGE)
        start()
    raise Stop("the first page did not show at four starts")


def sign_in(address: str, listed: str) -> None:
    press(first_page())
    press(wait("", 30, "the field for the address", "EditText"))
    write(address)
    hide_keyboard()
    button = wait("^Send verification code$", 30, "the button that sends the code")
    request = Request(CODES_MAX)
    row("note", "asks for code {count} of at most {count}", request.number, CODES_MAX)
    press(button)
    # The address field stays on the page until the mail is on its way, and it is an EditText too.
    wait(r"^Check your inbox\.$", 60, "the page for the code")
    press(wait("", 30, "the field for the code", "EditText"))
    ready(("code1", "code2")[request.number - 1], "the field for the code is there")
    write(code(request))  # The page sends the sixth digit off by itself.
    wait(re.escape(listed), 90, "the list with the Avibe of this walk")
    check(True, "signed in with code {count}", request.number)


def open_avibe(name: str, what: str) -> None:
    press(wait(re.escape(name), 60, what))
    wait(re.escape(name) + ", current instance", 90, "the Avibe, opened")
    time.sleep(8)


def in_front() -> bool:
    return bool(re.search(rf"ResumedActivity.*{re.escape(PACKAGE)}", adb("shell", "dumpsys", "activity", "activities")))


def switch_to(name: str, what: str) -> None:
    """The name at the top stands on the main pages only; the App may come back in a conversation or in the settings.
    Back is pressed only when neither the name nor the list shows up, for from the list it leaves the App."""
    for _ in range(5):
        end = time.monotonic() + 25
        while time.monotonic() < end:
            if node := find(r"current instance\. Switch instance|Add an instance"):
                if "Add an instance" not in f"{node.get('text')}{node.get('content-desc')}":
                    press(node)
                    time.sleep(2)
                return open_avibe(name, what)
            time.sleep(1)
        if in_front():
            adb("shell", "input", "keyevent", "KEYCODE_BACK")
        else:
            start()
    raise Stop("neither the name at the top nor the list", about=what)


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


def shown(package: str = "") -> dict[int, tuple[float, int]]:
    """Number of the message -> (seconds since 1970 when it was sent, how many notifications carry it)."""
    dump = adb("shell", "dumpsys", "notification", "--noredact", timeout=60)
    dump = dump.split("Notification List:", 1)[-1].split("Snoozed notifications", 1)[0]
    found: dict[int, tuple[float, int]] = {}
    for record in dump.split("NotificationRecord(")[1:]:
        if f"pkg={package or posted_by[0]} " not in record:
            continue
        if text := re.search(r"android\.text=\S+ \(PUSHWALK (\d+) (\d+)", record):
            number = int(text[1])
            found[number] = (float(text[2]), found.get(number, (0, 0))[1] + 1)
    return found


def hears(number: int, seconds: int) -> float | None:
    """Until message NUMBER stands among the notifications: the seconds since the partner said it."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if number in (there := shown()):
            return max(0.0, time.time() - there[number][0])
        time.sleep(0.5)
    return None


def rings(home: str, numbers: list[int], what: str) -> int:
    """The partner says one message after another, and each time the App is closed. The number of the last one in its chat."""
    times, late, last = [], [], 0
    before = partner.went_out(home)
    for number in numbers:
        if (said := partner.say(home, f"PUSHWALK {number}")) is None:
            raise Stop("the partner could not say its message", about=what)
        last = said
        if (after := hears(number, 60)) is None:
            late.append(number)
            row("note", "message {count} is not there after a minute", number)
        else:
            times.append(after)
            row("note", "message {count} is there, {seconds} s after it was said", number, after)
        adb("shell", "am", "kill", PACKAGE)
        time.sleep(8)
    for number in late:
        if (after := hears(number, 120)) is not None:
            times.append(after)
            row("note", "message {count} came late, {seconds} s after it was said", number, after)
    row("note", "the Avibe noted {count} of {count} as handed on", partner.went_out(home) - before, len(numbers), about=what)
    if times:
        times.sort()
        row("note", "half of them within {seconds} s, the last {seconds} s", times[len(times) // 2], times[-1], about=what)
    check(len(times) == len(numbers), "{count} of {count} shown", len(times), len(numbers), about=what)
    check(all(count == 1 for _, count in shown().values()), "none shown twice", about=what)
    return last


def tap(number: int) -> None:
    """Android lays four and more of one App in a bundle, and a press on it may only open the bundle: then the message is
    pressed again, as a person would."""
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb("shell", "wm", "dismiss-keyguard")
    time.sleep(1)
    adb("shell", "cmd", "statusbar", "expand-notifications")
    for presses in range(1, 4):
        picture(f"shade-{number}-{presses}")
        press(wait(rf"PUSHWALK {number} ", 30, "the message in the notifications"))
        end = time.monotonic() + 8
        while time.monotonic() < end:
            if in_front():
                return row("note", "the App opened at press {count}", presses)
            time.sleep(1)
    raise Stop("three presses on the message open nothing")


def leads_to(number: int, what: str) -> None:
    tap(number)
    time.sleep(6)
    there = wait(rf"PUSHWALK {number} ", 90, "the conversation with the message")
    front = adb("shell", "dumpsys", "activity", "activities")
    check(bool(there) and bool(re.search(rf"ResumedActivity.*{re.escape(PACKAGE)}", front)), "the tap leads to the conversation", about=what)
    end = time.monotonic() + 60
    while shown() and time.monotonic() < end:
        time.sleep(3)
    check(not shown(), "once read, its notifications are gone", about=what)


def sign_out() -> None:
    press(wait("Account and Avibes", 60, "the picture of the account"))
    press(wait("^Sign out on this device$", 30, "the button to sign out"))
    time.sleep(2)
    if sure := find("^Sign out$"):
        press(sure)
    wait("Continue with email", 90, "the first page after signing out")


def bound(home: str, signal: str, what: str) -> str:
    """One Avibe is bound with its own key, under the name sealed with it, and can be reached. Else the walk ends here,
    before another key is asked for. Its name on avibe.bot."""
    question = Pairing(home)
    ready(signal, "for the key of this Avibe")
    name, key = pairing(question)
    if not partner.bind(home, key):
        raise Stop("it was not bound to avibe.bot", about=what)
    if not partner.is_called(home, name):
        raise Stop("it is bound under another name than the sealed one, or that is not known", about=what)
    check(True, "bound to avibe.bot under the sealed name", about=what)
    if not partner.reachable(home):
        raise Stop("it cannot be reached through avibe.bot", about=what)
    check(True, "can be reached through avibe.bot", about=what)
    return name


def one_phone(home: str, what: str) -> None:
    end = time.monotonic() + 60
    while partner.phones(home) != 1 and time.monotonic() < end:
        time.sleep(3)
    check(partner.phones(home) == 1, "this Avibe would ring one device, and that is the phone", about=what)


def whole() -> None:
    address = account()
    ready("address", "the sealed address was opened")
    start()
    first_page()  # Before a key is asked for: a key works once, and a phone that reaches nobody would waste both.
    check(True, "the phone reaches avibe.bot")
    newest = bound("walnut", "key1", "the newest Avibe")
    older = bound("hazel", "key2", "the Avibe on 3.3.0")
    start()
    sign_in(address, newest)
    open_avibe(newest, "the newest Avibe")
    turned_on()
    one_phone("walnut", "the newest Avibe")
    closed_by_the_system()
    last = rings("walnut", list(range(1, 11)), "ten messages with the App closed")
    leads_to(10, "App closed")

    closed_by_the_system()
    check(partner.change("walnut", last, "PUSHWALK 11"), "the partner has changed message 10, which was read")
    after = hears(11, 120)
    check(after is not None, "a message that changed after it was read rings again")
    if after is not None:
        row("note", "message {count} is there, {seconds} s after it was said", 11, after)

    start()
    switch_to(older, "the Avibe on 3.3.0")
    one_phone("hazel", "the Avibe on 3.3.0")
    closed_by_the_system()
    rings("hazel", [21, 22, 23], "an Avibe that is not updated")
    leads_to(23, "an Avibe that is not updated")

    start()
    switch_to(newest, "the newest Avibe")
    sign_out()
    partner.say("walnut", "PUSHWALK 30")
    check(hears(30, 60) is None, "signed out: nothing rings any more")
    sign_in(address, newest)
    open_avibe(newest, "the newest Avibe")
    one_phone("walnut", "signed in again")
    closed_by_the_system()
    rings("walnut", [31], "signed in again, nothing pressed in the settings")

    adb("shell", "am", "force-stop", PACKAGE)
    partner.say("walnut", "PUSHWALK 41")
    check(hears(41, 60) is None, "ended by force: Android holds the message back")
    start()
    row("note", "opened again, the message came" if hears(41, 90) is not None else "opened again, the message did not come as a notification")


def rehearsal() -> None:
    """Up to the code, which is a made-up one: the box, the key, the field, and the page's refusal."""
    address = account()
    ready("address", "the sealed address was opened")
    start()
    try:
        sign_in(address, LISTED)
    except Stop:
        check(bool(find("Invalid or expired code")), "the sealed code was opened and typed, and the page refused it")


def stand_in() -> None:
    """Of a dry run: in place of Google the phone's own shell posts what the partners really say, each message under its id.
    So everything that says, waits, counts and presses is tried from inside the walk; only the road through Google is not."""
    posted_by[0] = "com.android.shell"
    there: dict[str, str] = {}

    def post() -> None:
        while True:
            for home in partner.HOMES:
                try:
                    for which, words in partner.said(home):
                        if there.get(which) != words and re.fullmatch(r"[A-Za-z0-9_-]+ PUSHWALK \d+ \d+", f"{which} {words.strip()}"):
                            adb("shell", stdin=f"cmd notification post -t Partner -c activity {ACTIVITY} {which} '{words.strip()}'\n")
                            there[which] = words
                except Exception:  # noqa: BLE001  # The base was busy, or adb: the next round does it.
                    pass
            time.sleep(1)

    threading.Thread(target=post, daemon=True).start()


def dry() -> None:
    """Sends no mail: the phone, the first page, the field, the button, the box."""
    address = account()
    ready("address", "the sealed address was opened")
    start()
    first_page()
    check(True, "the phone reaches avibe.bot")
    question = Pairing("walnut")
    ready("key1", "for a made-up key, and nothing is bound with it")
    check(bool(pairing(question)), "a sealed key that came after the question was opened")
    check(partner.waits_for_key("walnut", 7), "the program that binds lived beside the walk, and the watchman let it")
    check(not partner.is_called("walnut", "madeup01") and not partner.reachable("walnut", 1), "and nobody is bound")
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
    stand_in()
    last = rings("walnut", list(range(1, 11)), "a stand-in for Google, ten messages")
    tap(10)
    closed_by_the_system()
    check(partner.change("walnut", last, "PUSHWALK 11"), "the partner has changed message 10")
    check(hears(11, 60) is not None, "the changed message is seen")
    rings("hazel", [21, 22, 23], "a stand-in for Google, the Avibe on 3.3.0")
    check(partner.phones("walnut") == 0 and partner.phones("hazel") == 0, "no device stands in either Avibe")
    request = Request(CODES_MAX)
    ready("code1", "for a made-up code, and no mail was asked for")
    check(bool(code(request)), "a sealed code that came after the question was opened")


def first() -> None:
    """No account: twelve times a phone on which the App was never open. How often does the first page not show?"""
    for turn in range(1, 13):
        began = time.monotonic()
        start()
        first_page()
        check(True, "{count}: the first page, {seconds} s after the start", turn, time.monotonic() - began)
        adb("shell", "pm", "clear", PACKAGE)


def main() -> int:
    try:
        {"whole": whole, "rehearsal": rehearsal, "dry": dry, "first": first}[sys.argv[1]]()
    except Stop as stop:
        check(False, stop.sentence, *stop.numbers, about=stop.about)
    except Exception as error:  # noqa: BLE001  # Its text may hold a piece of a page.
        kinds = ("AssertionError", "IndexError", "KeyError", "TimeoutExpired", "TypeError", "ValueError", "FileNotFoundError")
        check(False, "the walk broke", about=next((kind for kind in kinds if kind == type(error).__name__), "another kind"))
    finally:
        KEY.unlink(missing_ok=True)
        (SIGNALS / "end").touch()
    row("sum", SUM, results.count(True), results.count(False))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
