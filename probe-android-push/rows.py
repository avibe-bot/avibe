"""rows.py LOG: of the walk's log only rows of a known form go into the public log. A strange one is counted, never shown."""
import re
import sys

TIME = r"\d\d:\d\d:\d\d "
WORDS = r"[A-Za-z0-9 ,.:;'()-]{1,200}"
FORMS = [re.compile(TIME + form) for form in (
    rf"(ok   |BAD  ){WORDS}", rf"READY (address|code[12]|1-10|11|21-23|31|41): {WORDS}",
    r"waits for the (word [a-z0-9]{1,10}|sealed address)", r"the word [a-z0-9]{1,10} is there",
    r"asks for code [12] of at most [12]", r"message \d{1,2} is there, \d{1,4}\.\d s after it was sent",
    r"the first page was seen only at start [234]", r"start [1-4]: no first page; \d{1,4} nodes seen, the App is (NOT )?in front",
    r"a box of another program lay over the App and is closed",
    r"after the App was opened again the message (came|did not come as a notification)",
    r"=== \d{1,3} good, \d{1,3} bad ===",
)]


def main(path: str) -> int:
    try:
        rows = open(path, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        print("there is no log of the walk")
        return 1
    strange = 0
    for row in rows:
        # A code has six digits and an address an "@"; no row of the walk has either, whatever its form.
        if any(form.fullmatch(row) for form in FORMS) and not re.search(r"\d{5}|@", row):
            print(row)
        else:
            strange += 1
    if strange:
        print(f"{strange} rows of an unknown form, not shown")
    return 0 if rows and not strange and re.fullmatch(TIME + r"=== [1-9]\d{0,2} good, 0 bad ===", rows[-1]) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
