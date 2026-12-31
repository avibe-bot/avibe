"""A disk that does not answer, and somebody opens the page with the models. silent_disk.py WORK VENV freezes|goes-on

The disk is a real one: a loop device behind the device mapper, suspended, its cache dropped. Whoever opens a file there waits in the kernel.
On it: the default folder and one project. Beside it: a project that answers, and a chat that is written to all the while.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
import kit  # noqa: E402
import scene  # noqa: E402

WORK, VENV, MUST = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]
DISK, SILENT_S = Path("/mnt/silent"), 40
shots = Path("shots-disk")
shots.mkdir(exist_ok=True)
bad = []


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


def root(words):
    done = subprocess.run(["sudo", "bash", "-c", words], capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise SystemExit(f"{words}: {done.stdout} {done.stderr}")
    return done.stdout.strip()


def silence():
    root("sync; echo 3 > /proc/sys/vm/drop_caches; dmsetup suspend --nolockfs --noflush silent")
    probe = subprocess.Popen(["cat", str(DISK / "app/.claude/settings.json")], stdout=subprocess.DEVNULL)
    time.sleep(2)
    must(probe.poll() is None, "the disk is silent: a plain `cat` of a file there still waits after 2 s")


root(f"truncate -s 96M /var/tmp/silent.img; L=$(losetup --find --show /var/tmp/silent.img); dmsetup create silent --table \"0 $(blockdev --getsz $L) linear $L 0\"; "
     f"mkfs.ext4 -q /dev/mapper/silent; mkdir -p {DISK}; mount /dev/mapper/silent {DISK}; chown {os.getuid()} {DISK}")
near = WORK / "near"
for folder, key in ((DISK / "work", "sk-ant-inert-default-0001"), (DISK / "app", "sk-ant-inert-silent-0002"), (near, "sk-ant-inert-near-0003")):
    (folder / ".claude").mkdir(parents=True)
    (folder / ".claude/settings.json").write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": key}}))
# A new person: the setup is not done yet.
kit.SEED = kit.SEED.replace("c.setup_completed = True", f"c.setup_completed = False; c.runtime.default_cwd = '{DISK / 'work'}'")
s = kit.start(VENV, WORK)
service = scene.Service(kit.BASE)
ids = [(made.get("project") or made)["id"] for made in (service.call("projects", {"folder_path": str(p), "display_name": n}) for p, n in ((near, "Near"), (DISK / "app", "Silent")))]
chat = service.call("sessions", {"project_id": ids[0], "agent_name": "vibey", "model": kit.MODEL, "title": "Near"})["id"]
print(f"    a chat in the folder that answers: {scene.answered(service, chat, 0, 90)} s", flush=True)
log = s.home / "logs/vibe_remote.log"


def scan():
    began = time.monotonic()
    try:
        items = scene.Service(kit.BASE).call("models/migration/scan", {})
        items = (items.get("scan") or items)["items"]
        return round(time.monotonic() - began, 2), sorted((each["id"], each["backend"], each.get("masked_detail")) for each in items)
    except Exception as error:  # noqa: BLE001
        return round(time.monotonic() - began, 2), f"{type(error).__name__} {str(error)[:200]}"


def waiting_threads():
    n = 0
    for pid in subprocess.run(["pgrep", "-f", f"{VENV}/"], capture_output=True, text=True).stdout.split():
        for task in Path(f"/proc/{pid}/task").glob("*/stat"):
            try:
                n += task.read_text().rsplit(")", 1)[1].split()[0] == "D"
            except OSError:
                pass
    return n


def stalls():
    return [line[:23] + line[line.find("Event loop"):][:60] for line in log.read_text(errors="replace").splitlines() if "Event loop has not answered" in line or "Event loop answered again" in line]


from playwright.sync_api import sync_playwright  # noqa: E402

play = sync_playwright().start().chromium.launch()
said, WHILE = [0], {}
QUIET = "有个项目文件夹暂时读不到|A project folder cannot be read right now"


def look(where, name, seconds, at=None):
    """Opens the page as a person does, leaves it open, and says what stands there at the end; a picture on the way too."""
    page = play.new_page(viewport={"width": 1280, "height": 900}, locale="zh-CN")
    text, began, first = "", time.monotonic(), None
    opened = began
    try:
        page.goto(kit.BASE + where, wait_until="domcontentloaded", timeout=seconds * 1000)
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            start = page.get_by_role("button", name=re.compile("Get started|立即开始"))
            if where == "/setup" and start.count() and start.first.is_enabled():
                start.first.click()
                began = time.monotonic()
            page.wait_for_timeout(1000)
            if at and time.monotonic() - opened > at:
                page.screenshot(path=str(shots / f"{name}-after-{at}s.png"), timeout=10_000)
                WHILE[name] = " ".join(page.evaluate("document.querySelector('main')?.innerText ?? document.body.innerText").split())
                at = None
            now = page.evaluate("document.querySelector('main')?.innerText ?? document.body.innerText")
            if first is None and re.search("Add model providers|添加模型供应商|Migrate configuration|Add API key", now) and not re.search("Loading|加载中|正在读取", now):
                first = round(time.monotonic() - began, 1)
        print(f"    {name}: the page stands complete after {first} s", flush=True)
        text = " ".join(page.evaluate("document.querySelector('main')?.innerText ?? document.body.innerText").split())
        page.screenshot(path=str(shots / f"{name}.png"), timeout=10_000)
    except Exception as error:  # noqa: BLE001
        text = f"the page could not be read: {type(error).__name__} {str(error)[:120]} {text}"
    page.close()
    print(f"    THE PAGE {where} ({name}): {text[:900]!r}", flush=True)
    return text, first


def round_of(where, name):
    took, before = scan()
    must(isinstance(before, list) and len(before) >= 2, f"{name}: every folder answers, found after {took} s: {before}")
    healthy = look(where, f"{name}-1-answers", 8)
    old, waits, status, run = len(stalls()), [], [], threading.Event()

    def write():
        while not run.is_set():
            said[0] += 1
            began = time.monotonic()
            try:
                waits.append(scene.answered(scene.Service(kit.BASE), chat, said[0], 60) or 999)
            except Exception as error:  # noqa: BLE001
                waits.append(round(time.monotonic() - began, 1) if time.monotonic() - began > 3 else 999)
                print(f"    writing: {type(error).__name__} {str(error)[:100]}", flush=True)

    def ask():
        mine = scene.Service(kit.BASE)
        while not run.is_set():
            began = time.monotonic()
            try:
                mine.call("models/runtime/status")
            except Exception:  # noqa: BLE001
                pass
            status.append(round(time.monotonic() - began, 2))
            time.sleep(0.3)

    silence()
    calm = waiting_threads()
    threads = [threading.Thread(target=each, daemon=True) for each in (write, ask)]
    for each in threads:
        each.start()
    silent_from = time.monotonic()
    back = threading.Timer(SILENT_S, lambda: root("dmsetup resume silent"))
    back.start()
    with ThreadPoolExecutor(11) as pool:
        asked = [pool.submit(lambda: (time.sleep(4), scan())[1]) for _ in range(10)]  # The page asks first, as with a person.
        counted = pool.submit(lambda: (time.sleep(20), waiting_threads())[1])
        text, stands = look(where, f"{name}-2-silent", SILENT_S + (40 if where == "/setup" else 10), at=15)  # It stays open until the disk is back.
        stuck = counted.result()
        print(f"    threads that wait in the kernel: {calm} before the page, {stuck} after it and ten looks", flush=True)
        results = [each.result() for each in asked]
    back.join()
    time.sleep(3)
    run.set()
    for each in threads:
        each.join(70)
    now = stalls()[old:]
    print(f"    ten looks: {results[:3]} ... longest {max(r[0] for r in results)} s", flush=True)
    print(f"    answers: {waits}\n    asked the service itself {len(status)} times, longest wait {max(status)} s\n    the loop in the log: {now}", flush=True)
    longest = max([*waits, *status])
    print(f"NUMBERS {s.version} {name}: the disk silent for {SILENT_S} s; the other chat waited at most {max(waits)} s ({len(waits)} messages); the service itself at most {max(status)} s; "
          f"the page stood complete after {stands} s", flush=True)
    if MUST == "freezes":
        must(longest > 15 and bool(now), f"{name}: as reported, the whole Avibe stands still, {longest} s")
    else:
        must(max(waits) < 10 and max(status) < 3, f"{name}: a chat is answered all the while, longest {max(waits)} s; the service itself {max(status)} s")
        must(not now, f"{name}: the main loop never stood for two seconds: {now}")
        must(max(r[0] for r in results) < SILENT_S - 5, f"{name}: a look at a silent folder comes back by itself, after at most {max(r[0] for r in results)} s of {SILENT_S}")
        must(stuck - calm <= 4, f"{name}: ten looks and the page hold {stuck - calm} threads")
        must(stands is not None and stands < 15, f"{name}: the page stands complete after {stands} s, the disk still silent")
        must(len(text) > 80 and not re.search("could not be read|Loading|加载中", text), f"{name}: the page stands")
        must(all("409" in r[1] if isinstance(r[1], str) else len(r[1]) > 1 for r in results), f"{name}: a look that failed is an error or names what is missing, never an empty list")
        if where == "/setup":
            print(f"    THE PAGE {where} after 15 s: {WHILE.get(f"{name}-2-silent", '')[:700]!r}", flush=True)
            must(bool(re.search(QUIET, WHILE.get(f"{name}-2-silent", ""))), f"{name}: the quiet line stands there while the disk is silent")
            must(not re.search(QUIET, text), f"{name}: it is gone by itself, half a minute after the disk is back")
    took, after = scan()
    must(after == before, f"{name}: the disk answers again, the same is found under the same names after {took} s" + ("" if after == before else f": {after}"))
    return healthy


try:
    round_of("/setup", "setup")
    service.call("config", {"setup_completed": True})
    round_of("/settings/models", "settings")
except (SystemExit, Exception) as error:  # noqa: BLE001
    must(False, f"the walk did not come to its end: {type(error).__name__} {str(error)[:1500]}")
finally:
    subprocess.run(["sudo", "dmsetup", "resume", "silent"], capture_output=True)
    print(f"RESULT a silent disk, {s.version}, must be {MUST}: " + ("AS IT MUST" if not bad else f"RED {bad}"), flush=True)
    subprocess.run(["cp", str(log), f"shots-disk/{MUST}.log"])
    s.stop()
    for picture in shots.glob("se*.png"):
        picture.rename(shots / f"{MUST}-{picture.name}")
    subprocess.run(["sudo", "bash", "-c", f"umount -l {DISK}; dmsetup remove --retry silent; losetup -D; rm -f /var/tmp/silent.img"], capture_output=True)
os._exit(1 if bad else 0)
