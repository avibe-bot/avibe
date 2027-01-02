"""partner.py: how the two homes end, and how a bound one is known. Real processes in a fence of their own: sudo python3 test_partner.py
Without root and Linux only the parts that need neither."""
import json, os, shutil, signal, subprocess, sys, tempfile, time
from pathlib import Path

top = Path(tempfile.mkdtemp(prefix="fence-test-")).resolve()
os.environ["RUNNER_TEMP"] = str(top)
sys.dont_write_bytecode = True
import partner

cases = []
def case(what, ok): cases.append(bool(ok)); print("ok  " if ok else "BAD ", what, flush=True)
def red(call):
    try: call()
    except SystemExit as stop: return str(stop) or "red"
    return ""
def homes(): (partner.ROOT / "walnut").mkdir(parents=True, exist_ok=True)


# --- who belongs to the homes: an asking without signals, on a made-up list of processes
case("nothing is ended by its number", "os.kill" not in Path(partner.__file__).read_text() and "signal" not in vars(partner))
real, partner.PROC = partner.PROC, top / "proc"
def process(number, environ=b"HOME=/home/x\0", cwd="/", exe="/bin/sh", state="S", flags=0):
    entry = partner.PROC / str(number); shutil.rmtree(entry, ignore_errors=True); entry.mkdir(parents=True)
    (entry / "stat").write_text(f"{number} (a) b) {state} 1 1 1 0 -1 {flags} 0")
    if environ is not None: (entry / "environ").write_bytes(environ)
    else: (entry / "environ").mkdir()  # It is there and cannot be read.
    for link, to in (("cwd", cwd), ("exe", exe)):
        if to: (entry / link).symlink_to(to)
ROOT = str(partner.ROOT)
process(1); process(2, environ=b"", exe=None, flags=0x208040); process(3, environ=b"HOME=" + ROOT.encode() + b"-old\0", cwd=ROOT + "-old", exe=ROOT + "-old/sh")
process(4, environ=b"WORD=" + ROOT.encode() + b"/walnut\0")
case("a folder with a like name, or a mention of ours, is not ours", partner.outside() == 0)
process(5, environ=b"A=1\0AVIBE_HOME=" + ROOT.encode() + b"/walnut/avibe\0"); process(6, cwd=ROOT + "/hazel (deleted)"); process(7, exe=ROOT + "/walnut/x")
process(8, cwd=ROOT, state="Z")
case("its home, its work or its program make it ours; one that has ended does not count", partner.outside() == 3)
def unknown(what, number=9, **how):
    """It lives, and a part of it cannot be read: the answer must not be a number."""
    process(number, **how); case(what, "cannot be read" in red(partner.outside)); shutil.rmtree(partner.PROC / str(number))
def without(part, **how): process(9, **how); (partner.PROC / "9" / part).unlink()
unknown("it lives, its surroundings cannot be read", environ=None)
without("environ", cwd=ROOT); case("it lives, and its surroundings are not there", "cannot be read" in red(partner.outside))
without("environ"); case("the same with a stranger's folder: still not known", "cannot be read" in red(partner.outside))
unknown("it lives, and its folder of work is not there", cwd=None)
unknown("it lives, is no thread of the kernel, and has no program", exe=None)
without("stat"); case("its state is not there, but its entry is: not known", "cannot be read" in red(partner.outside))
without("environ", state="Z"); case("one that has ended needs no surroundings", partner.outside() == 3)
shutil.rmtree(partner.PROC / "9")
was = partner.places
def ends_meanwhile(entry):
    if entry.name == "9": shutil.rmtree(entry); raise FileNotFoundError
    return was(entry)
process(9, cwd=ROOT); partner.places = ends_meanwhile; case("one that ends while it is read does not count", partner.outside() == 3)
def another(entry):
    if entry.name == "9" and not seen: seen.append(1); process(9, cwd=ROOT); raise ProcessLookupError
    return was(entry)
seen = []; process(9); partner.places = another; case("its number belongs to another by now: that one is asked too", partner.outside() == 4)
partner.places = was
partner.PROC = real

# --- a bound Avibe is known by its own address
def answers(text, code=0): partner.run = lambda *_, **__: subprocess.CompletedProcess([], code, text)
right = dict(schema_version=1, ok=True, kind="remote_status", paired=True, public_url="https://walnut01-app.avibe.bot")
def known(): return partner.is_called("walnut", "walnut01")
answers(json.dumps(right)); case("bound under the sealed name", known())
for what, more in {"another name": dict(public_url="https://walnut02-app.avibe.bot"), "a longer name": dict(public_url="https://walnut011-app.avibe.bot"),
                   "not bound": dict(paired=False), "bound is a word": dict(paired="true"), "no address": dict(public_url=None), "not well": dict(ok=False),
                   "well is a number": dict(ok=1), "an answer of another kind": dict(kind="remote_pair"), "it is being unbound": dict(binding_state="unbinding")}.items():
    answers(json.dumps(right | more)); case(f"not known as the sealed one: {what}", not known())
for code in (1, 2, 125, -9):
    answers(json.dumps(right), code); case(f"a right answer of a command that ended with {code}", not known())
answers(json.dumps(right | dict(ok=False)), 1); case("the case of QA: ended with 1, not well, bound, the right address", not known())
for field in right:
    answers(json.dumps(right)[:-1] + f', "{field}": {json.dumps(right[field])}' + "}"); case(f"the field {field} twice", not known())
for what, text in {"nothing": "", "a list": "[]", "words": "no answer", "two answers": json.dumps(right) * 2, "cut short": json.dumps(right)[:-1]}.items():
    answers(text); case(f"no answer: {what}", not known())
case("nor does such a one count as reachable", not partner.reachable("walnut", 0))

# --- the fence, with the kernel of this machine
if sys.platform == "linux" and os.geteuid() == 0:
    partner.FENCE = Path("/sys/fs/cgroup/pushwalk-test")
    case("without a fence nothing is started", red(partner.end) == "" and not partner.ROOT.exists())
    try: subprocess.run(["true"], preexec_fn=partner.enter); case("a program that cannot enter the fence is not started", False)
    except (OSError, subprocess.SubprocessError): case("a program that cannot enter the fence is not started", True)
    homes(); case("homes without a fence: red, and they stay", red(partner.end) and partner.ROOT.exists())
    like = top / "homes-old"; like.mkdir()
    stranger = subprocess.Popen(["bash", "-c", "while :; do sleep 1; done", str(like)], cwd=like, env={"HOME": str(like)})
    partner.FENCE.mkdir(); (partner.FENCE / "made-inside").mkdir()
    # One that is deaf to every word, one that has left its parent, its session, its name and its surroundings, and one in a fence made inside.
    subprocess.Popen(["bash", "-c", "trap '' TERM HUP INT; while :; do sleep 1; done"], preexec_fn=partner.enter, start_new_session=True)
    subprocess.run(["bash", "-c", "cd /; (env -i setsid sleep 600 > /dev/null 2>&1 &)"], preexec_fn=partner.enter)
    inner = subprocess.Popen(["sleep", "600"], preexec_fn=partner.enter); (partner.FENCE / "made-inside/cgroup.procs").write_text(str(inner.pid))
    time.sleep(1); case("the stranger lives before the end", stranger.poll() is None); inside = (partner.FENCE / "cgroup.procs").read_text().split()
    case("who has detached is still in the fence", len(inside) >= 2 and not partner.closed())
    escaped = subprocess.Popen(["sleep", "600"], env={"AVIBE_HOME": ROOT + "/walnut/avibe"})
    case("one outside the fence: red, the homes stay, and it is not ended", "outside" in red(partner.end) and partner.ROOT.exists() and escaped.poll() is None)
    case("all in the fence are gone all the same", not any(Path("/proc", number).exists() and " Z " not in Path("/proc", number, "stat").read_text() for number in inside) and not partner.FENCE.exists())
    escaped.kill(); escaped.wait(); partner.FENCE.mkdir()
    really = partner.closed
    partner.closed = lambda: False; case("one that does not go: red, and the homes stay", "still in the fence" in red(lambda: partner.end(1)) and partner.ROOT.exists())
    left = [3]
    def late(): left[0] -= 1; return left[0] < 0 and really()
    partner.closed = late; case("one that goes late is waited for, then the homes are deleted", red(partner.end) == "" and not partner.ROOT.exists() and not partner.FENCE.exists())
    partner.closed = really
    case("the stranger with the like name was never touched", stranger.poll() is None and like.exists())
    stranger.send_signal(signal.SIGKILL); stranger.wait()
else:
    print("the fence itself needs root and Linux: NOT tried here")
shutil.rmtree(top, ignore_errors=True)
print(f"{sum(cases)} of {len(cases)}"); sys.exit(0 if all(cases) else 1)
