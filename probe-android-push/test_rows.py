"""rows.py offline: what may stand in the public log, and when a log is good. python3 test_rows.py"""
import ast, contextlib, io, json, sys, tempfile
from pathlib import Path
sys.dont_write_bytecode = True
import rows

GOOD = {"at": "08:00:00", "kind": "ok", "say": "signed in with code {count}", "about": "", "n": [1]}
SUM = {"at": "08:00:01", "kind": "sum", "say": rows.SUM, "about": "", "n": [1, 0]}
bad = 0


def case(name, lines, green, hidden=()):
    global bad
    with tempfile.NamedTemporaryFile("w", dir=Path(__file__).parent, suffix=".log") as log, contextlib.redirect_stdout(io.StringIO()) as said:
        log.write("\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines)); log.flush()
        result = rows.main(log.name)
    ok = (result == 0) == green and not any(text in said.getvalue() for text in hidden)
    print(("ok   " if ok else "BAD  ") + name); bad |= not ok


case("a good log is green", [GOOD, SUM], True)
case("free text in a known form", [GOOD, "08:00:00 ok   arbitrary sample 123 456", SUM], False, ["arbitrary", "123"])
case("a sentence that is not the walk's", [GOOD | {"say": "arbitrary sample 123 456", "n": []}, SUM], False, ["arbitrary", "123"])
case("a subject that is not the walk's", [GOOD | {"about": "a@b.c"}, SUM], False, ["a@b.c"])
case("a known sentence with something behind it", [GOOD | {"say": GOOD["say"] + " 123 456"}, SUM], False, ["123"])
case("six digits as a number", [GOOD | {"n": [123456]}, SUM], False, ["123456"])
case("six digits in two numbers", [GOOD | {"n": [123, 456]}, SUM], False, ["123", "456"])
case("three digits where a count belongs", [GOOD | {"n": [123]}, SUM], False, ["123"])
case("digits as text", [GOOD | {"n": ["12"]}, SUM], False, ["12"])
case("one more field", [GOOD | {"more": "123456"}, SUM], False, ["123456"])
case("a kind that stands twice, bad and then ok", [json.dumps(GOOD)[:-1] + ', "kind": "ok"}', SUM], False)
case("the same the other way round", ['{"kind": "BAD", ' + json.dumps(GOOD)[1:], SUM], False)
case("a text of more than one line from the source", [GOOD | {"say": next(n.value for n in ast.walk(ast.parse((Path(__file__).parent / "box.py").read_text())) if isinstance(n, ast.Constant) and "\n" in str(n.value)), "n": []}, SUM], False, ["custodian"])
case("a time that is none", [GOOD | {"at": "12:34:56 secret"}, SUM], False, ["secret"])
case("a bad row under a good sum", [GOOD, GOOD | {"kind": "BAD"}, SUM], False)
case("a bad row under a true sum", [GOOD, GOOD | {"kind": "BAD"}, SUM | {"n": [1, 1]}], False)
case("two sums", [GOOD, SUM, SUM], False)
case("two sums that differ", [GOOD, SUM | {"n": [0, 1]}, SUM], False)
case("a row after the sum", [GOOD, SUM, GOOD], False)
case("no sum", [GOOD], False)
case("a sum and nothing else", [SUM | {"n": [0, 0]}], False)
case("an empty log", [], False)
sys.exit(bad)
