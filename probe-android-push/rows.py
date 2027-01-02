"""What the walk writes down, and what of it the public log may show.

The walk writes one JSON object for each row into a file that stays on the machine: a kind, a sentence, whom it is about,
and numbers. `rows.py LOG` prints a row only if sentence and subject are literals of the walk's own public source and each
number fits its place; what it prints it puts together itself. Anything else is counted, never shown, and makes the run red.
"""
import ast
import json
import re
import sys
import time
from pathlib import Path

KINDS = {"ok": "ok   ", "BAD": "BAD  ", "READY": "READY ", "note": ""}
SUM = "=== {count} good, {count} bad ==="
# count: below a hundred. seconds: one decimal, below ten thousand. Six digits in one piece fit neither.
SLOTS = {"count": lambda n: type(n) is int and 0 <= n < 100, "seconds": lambda n: type(n) is float and 0 <= n < 10000}


def write(kind: str, sentence: str, *numbers: float, about: str = "") -> None:
    print(json.dumps({"at": time.strftime("%H:%M:%S", time.gmtime()), "kind": kind, "say": sentence, "about": about, "n": numbers}), flush=True)


def literals() -> set[str]:
    here = Path(__file__).parent
    return {node.value for name in ("pushwalk.py", "box.py") for node in ast.walk(ast.parse((here / name).read_text()))
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.isascii() and node.value.isprintable()}


def once(pairs: list[tuple[str, object]]) -> dict:
    """A name that stands twice in a row would let the last one hide the first."""
    if len({name for name, _ in pairs}) != len(pairs):
        raise ValueError
    return dict(pairs)


def put_together(row: object, known: set[str]) -> str | None:
    if type(row) is not dict or set(row) != {"at", "kind", "say", "about", "n"} or type(row["n"]) is not list:
        return None
    at, kind, sentence, about, numbers = row["at"], row["kind"], row["say"], row["about"], row["n"]
    if not all(type(part) is str for part in (at, kind, sentence, about)) or not re.fullmatch(r"[0-2]\d:[0-5]\d:[0-5]\d", at, re.A):
        return None
    if kind == "sum":
        if sentence != SUM or about:
            return None
    elif kind not in KINDS or sentence not in known or (about and about not in known):
        return None
    slots = re.findall(r"\{(\w+)\}", sentence)
    if len(slots) != len(numbers) or not all(slot in SLOTS and SLOTS[slot](n) for slot, n in zip(slots, numbers)):
        return None
    for number in numbers:
        sentence = re.sub(r"\{\w+\}", f"{number:.1f}" if type(number) is float else str(number), sentence, count=1)
    return f"{at} {KINDS.get(kind, '')}{about + ': ' if about else ''}{sentence}"


def main(path: str) -> int:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        print("there is no log of the walk")
        return 1
    known, rows, strange = literals(), [], 0
    for line in lines:
        try:
            row = json.loads(line, object_pairs_hook=once)
        except ValueError:
            row = None
        shown = put_together(row, known)
        if shown is None:
            strange += 1
        else:
            rows.append(row)
            print(shown)
    good, bad = (sum(row["kind"] == kind for row in rows) for kind in ("ok", "BAD"))
    sums = [row for row in rows if row["kind"] == "sum"]
    right = len(sums) == 1 and rows[-1] is sums[0] and sums[0]["n"] == [good, bad]
    if strange:
        print(f"{strange} rows that are not the walk's own, not shown")
    if not right:
        print("the sum at the end is missing, double or wrong")
    return 0 if right and not strange and good and not bad else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
