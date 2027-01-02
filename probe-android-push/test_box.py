"""box.py offline, with a made-up key and made-up digits: what must never be taken. python3 test_box.py"""
import base64, os, subprocess, sys, tempfile
from pathlib import Path

home = Path(tempfile.mkdtemp(dir=Path(__file__).parent))
key = home / "k.pem"
subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", key], check=True, capture_output=True)
pub = subprocess.run(["openssl", "pkey", "-in", key, "-pubout"], check=True, capture_output=True).stdout
(home / "p.pem").write_bytes(pub)
os.environ.update(WALK_BOX="box", GITHUB_RUN_ID="77", WALK_KEY=str(key))
sys.dont_write_bytecode = True
import box


def seal(text):
    done = subprocess.run(["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", home / "p.pem", "-pkeyopt", "rsa_padding_mode:oaep",
                           "-pkeyopt", "rsa_oaep_md:sha256", "-pkeyopt", "rsa_mgf1_md:sha256"], input=text.encode(), capture_output=True, check=True)
    return base64.b64encode(done.stdout).decode()


class Clock:
    now = 0.0
    def monotonic(self): return self.now
    def sleep(self, seconds): self.now += 60 * seconds  # Some tries until the limit are as good as hundreds.
    def strftime(self, *_): return "00:00:00"
    def gmtime(self): return None


def world(tree, head="new", slow=0.0):
    clock = Clock(); box.time = clock
    box.box_head = lambda: head
    def laid(name, _):
        clock.now += slow
        return tree[name]
    box.laid = laid


def ends(call):
    try: return ("took", call())
    except box.Stop as stop: return ("stop", str(stop))


def question(before="old", number=1, most=2):
    """What the walk asks right before the press: the box stands on BEFORE then."""
    box.Request.asked = number - 1
    now, box.box_head = box.box_head, lambda: before
    try: return box.Request(most)
    finally: box.box_head = now


one, two = seal("111111"), seal("222222")
cases = []
def case(what, ok): cases.append(ok); print("ok  " if ok else "BAD ", what)
def asks(number=1, **more): return ends(lambda: box.code(question(number=number, **more)))
world({"77-code-1.b64": one}); case("code 1 is taken for mail 1", asks() == ("took", "111111"))
world({"77-code-1.b64": one, "go.txt": "77 go"}); case("code 1 in a later commit is not taken for mail 2", asks(2)[0] == "stop")
world({"77-code-1.b64": one, "77-code-2.b64": two}); case("code 2 beside code 1 is the one for mail 2", asks(2) == ("took", "222222"))
world({"76-code-1.b64": one}); case("the file of another run is not taken", asks()[0] == "stop")
world({"77-code-1.b64": one}, head="old"); case("the commit from before the question does not count", asks()[0] == "stop")
world({"77-code-1.b64": one}); case("an unknown box before the question: nothing is asked", asks(before=None)[0] == "stop" and box.Request.asked == 0)
world({"77-code-1.b64": one}); case("more questions than agreed: nothing is asked", asks(2, most=1)[0] == "stop")
world({"77-code-1.b64": one}); once = question(); first = ends(lambda: box.code(once)); case("one question has one answer", first == ("took", "111111") and ends(lambda: box.code(once))[0] == "stop")
world({"77-code-1.b64": one, "77-code-2.b64": two}); early = question(); later = question(number=2); case("an older question gets none after a newer one", ends(lambda: box.code(early))[0] == "stop")
world({"77-code-1.b64": one}, slow=1201); case("what is read after the limit is not used", asks()[0] == "stop")
world({"77-code-1.b64": one + "!"}); case("a sealed text with something behind it", asks()[0] == "stop")
for bad in ("12345", "1234567", "١٢٣٤٥٦", "12345a", "123456\n", "123456 7"):
    world({"77-code-1.b64": seal(bad)}); case(f"not exactly six ASCII digits ({len(bad)} characters)", asks()[0] == "stop")
world({"go.txt": "77 go"}); case("the word for this run counts", ends(lambda: box.word("go", 1)) == ("took", None))
world({"go.txt": "76 go"}); case("the word for another run does not", ends(lambda: box.word("go", 1))[0] == "stop")
world({"go.txt": "77 go"}, slow=61); case("a word read too late does not", ends(lambda: box.word("go", 1))[0] == "stop")
world({"77-names.b64": seal('{"email":"a@example.com","name":"n"}')}); case("the sealed address is read", ends(box.account) == ("took", "a@example.com"))
world({"77-names.b64": seal('{"email":"a; reboot","name":"n"}')}); case("an address with other characters is not", ends(box.account)[0] == "stop")


def wants(which="walnut", before="old"):
    box.Pairing.asked = set()
    now, box.box_head = box.box_head, lambda: before
    try: return box.Pairing(which)
    finally: box.box_head = now


KEY = "vrp_" + "a" * 32
FIELDS = {"run": "77", "attempt": "1", "scene": "walnut", "after": "old", "name": "walnut01", "key": KEY}
pair = lambda **more: seal(box.json.dumps(FIELDS | more))  # noqa: E731
def gets(which="walnut", **more): return ends(lambda: box.pairing(wants(which, **more)))
def refused(what, text, which="walnut"): world({f"77-pair-{which}.b64": text}); case(what, gets(which)[0] == "stop")
world({"77-pair-walnut.b64": pair()}); case("the sealed key is read, with its name", gets() == ("took", ("walnut01", KEY)))
world({"77-pair-hazel.b64": pair(scene="hazel", name="h01")}); case("and hazel's, with its own", gets("hazel") == ("took", ("h01", KEY)))
world({"77-pair-walnut.b64": pair()}); case("the file of one Avibe is not read for the other", gets("hazel")[0] == "stop")
refused("walnut's answer under hazel's name", pair(), "hazel")
refused("hazel's answer under walnut's name", pair(scene="hazel"))
refused("the answer to an earlier question, laid again", pair(after="older"))
refused("an answer that names the new head, not the one before it", pair(after="new"))
refused("the answer for another run under this run's name", pair(run="76"))
refused("the answer for another attempt", pair(attempt="2"))
refused("an attempt that is a number", pair(attempt=1))
for name in FIELDS:
    refused(f"without the field {name}", seal(box.json.dumps({k: v for k, v in FIELDS.items() if k != name})))
    refused(f"the field {name} twice", seal(box.json.dumps(FIELDS)[:-1] + f', "{name}": {box.json.dumps(FIELDS[name])}' + "}"))
refused("one field more", pair(more="x"))
refused("no object", seal("[]"))
world({"76-pair-walnut.b64": pair()}); case("the file of another run is not read", gets()[0] == "stop")
world({"77-pair-walnut.b64": pair()}, head="old"); case("a key from before the question does not count", gets()[0] == "stop")
world({"77-pair-walnut.b64": pair()}); case("an unknown box before the question: no key is asked for", ends(lambda: wants(before=None))[0] == "stop")
world({"77-pair-walnut.b64": pair()}, slow=1201); case("a key that is read after the limit is not used", gets()[0] == "stop")
world({"77-pair-walnut.b64": pair()}); once = wants(); first = ends(lambda: box.pairing(once)); case("one question has one key", first[0] == "took" and ends(lambda: box.pairing(once))[0] == "stop")
wants(); case("an Avibe asks for its key once", ends(lambda: box.Pairing("walnut"))[0] == "stop")
case("no third Avibe", ends(lambda: wants("other"))[0] == "stop")
for size, good in ((7, False), (8, True), (64, True), (65, False)):
    world({"77-pair-walnut.b64": pair(key="vrp_" + "k" * size)}); case(f"a key with {size} characters is {'taken' if good else 'refused'}", (gets()[0] == "took") == good)
for bad in (dict(key="vrp_aaaaaaaa b"), dict(key=KEY + "\n"), dict(key="sk-" + "a" * 32), dict(key=5), dict(name="a; reboot"), dict(name="Walnut"), dict(name="ab"), dict(name=None)):
    refused(f"another form: {bad}"[:40].replace("\n", " "), pair(**bad))
longest = FIELDS | dict(run="1" * 15, after="f" * 40, name="n" * 40, key="vrp_" + "k" * 64)
case("the longest text fits into the seal", len(box.json.dumps(longest, separators=(",", ":"))) <= 318 and bool(seal(box.json.dumps(longest, separators=(",", ":")))))
subprocess.run(["rm", "-rf", home])
sys.exit(0 if all(cases) else 1)
