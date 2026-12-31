"""An import into the Model Hub, and a disk that does not answer or is away. silent_import.py WORK VENV before|after

Same disk as in silent_disk.py: suspended behind the device mapper, or taken off. Beside it a project that answers and a chat that is written to.
  1 he presses "Start migration" and the switch while the disk is silent; the same press afterwards
  2 the import was cut off (killed) with the keys out, or before the first; Avibe starts with the disk silent; it comes back
  3 the same, the disk is not plugged in; it is plugged in again
  4 the same as 2 with a login besides, a made-up one
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
import kit  # noqa: E402
import scene  # noqa: E402

WORK, VENV, MUST = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]
DISK = Path("/mnt/silent")
bad, said, numbers, PAGES, CHOSEN = [], [0], [], [], []
SCENES = os.environ.get("SCENES") or "page press silent unplugged login"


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
    probe = subprocess.Popen(["cat", str(files[1])], stdout=subprocess.DEVNULL)
    time.sleep(2)
    must(probe.poll() is None, "the disk is silent: a plain `cat` of a file there still waits after 2 s")


def answers():
    root("dmsetup resume silent")


def unplug():
    root(f"sync; umount -l {DISK}")
    must(not files[1].parent.exists(), "the disk is away, its folders are not there")


def plug():
    root(f"mount /dev/mapper/silent {DISK}")


root(f"truncate -s 96M /var/tmp/silent.img; L=$(losetup --find --show /var/tmp/silent.img); dmsetup create silent --table \"0 $(blockdev --getsz $L) linear $L 0\"; "
     f"mkfs.ext4 -q /dev/mapper/silent; mkdir -p {DISK}; mount /dev/mapper/silent {DISK}; chown {os.getuid()} {DISK}")
near = WORK / "near"
files = [folder / ".claude/settings.json" for folder in (near, DISK / "app")]


def fresh(n):
    """New keys in both projects, so that there is something to import again."""
    for path, name in zip(files, ("near", "disk")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": f"sk-ant-inert-{name}-000{n}"}}))
    os.sync()


def keys_in():
    return [b"sk-ant-inert" in path.read_bytes() for path in files]


fresh(1)
kit.SEED = kit.SEED.replace("c.language = 'en'", "c.language = 'zh'")
s = kit.start(VENV, WORK)
ids = [(made.get("project") or made)["id"] for made in (scene.Service(kit.BASE).call("projects", {"folder_path": str(p), "display_name": n}) for p, n in ((near, "Near"), (DISK / "app", "Disk")))]
chat = scene.Service(kit.BASE).call("sessions", {"project_id": ids[0], "agent_name": "vibey", "model": kit.MODEL, "title": "Near"})["id"]
log, journal = s.home / "logs/vibe_remote.log", s.home / "state/native-takeover/current.json"


def call(path, data=None, method=None):
    """What came back and after how long."""
    began = time.monotonic()
    try:
        got = scene.Service(kit.BASE).call(path, data, method)
    except Exception as error:  # noqa: BLE001
        got = f"{type(error).__name__} {str(error)[:260]}"
    return got, round(time.monotonic() - began, 2)


def scan():
    got, took = call("models/migration/scan", {})
    return (got if isinstance(got, str) else (got.get("scan") or got)["items"]), took


def wanted(login=False):
    rows, took = scan()
    if isinstance(rows, str):
        raise SystemExit(f"nothing to import: {rows}")
    rows = [each for each in rows if each["proposed_action"] == "import"]
    print(f"    to import, found after {took} s: {[(each['backend'], each.get('kind'), each.get('masked_detail')) for each in rows]}", flush=True)
    if login and "oauth_native" not in {each.get("kind") for each in rows}:
        raise SystemExit("the login is not offered for import")
    return [each["id"] for each in rows]


def written(limit=60):
    """Until it has been answered, over a service that may still be starting. Seconds, or None."""
    said[0] += 1
    n, began, sent = said[0], time.monotonic(), False
    while time.monotonic() - began < limit:
        try:
            mine = scene.Service(kit.BASE)
            if not sent:
                mine.say(chat, n)
                sent = True
            if any(f"Answer {n} of" in (r.get("text") or "") and r["author"] != "user" for r in mine.rows(chat)):
                return round(time.monotonic() - began, 1)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.3)
    return None


def phase():
    try:
        return json.loads(journal.read_text())["phase"]
    except (OSError, ValueError):
        return None


def lines(since, *words):
    return [line[:23] + " " + line[24:][-230:] for line in log.read_text(errors="replace").splitlines()[since:] if any(word in line for word in words)]


def length():
    return len(log.read_text(errors="replace").splitlines())


def hard_end():
    mine = {str(os.getpid()), str(os.getppid())}
    for pid in subprocess.run(["pgrep", "-f", f"{VENV}/"], capture_output=True, text=True).stdout.split():
        if pid not in mine:
            subprocess.run(["kill", "-KILL", pid], capture_output=True)


def service_pids():
    mine = {str(os.getpid()), str(os.getppid())}
    return [int(pid) for pid in subprocess.run(["pgrep", "-f", f"{VENV}/"], capture_output=True, text=True).stdout.split() if pid not in mine]


def cut(at, n, login=False):
    """The import is pressed and Avibe is killed the moment its journal says so."""
    for again in range(6):
        fresh(f"{n}{again}")
        if login:
            path = WORK / "home/.claude/.credentials.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"claudeAiOauth": {"accessToken": f"inert-access-{again}", "refreshToken": f"inert-refresh-{again}", "expiresAt": int((time.time() + 86400) * 1000)}}))
        chosen, pids, reply = wanted(login), service_pids(), []
        CHOSEN.append(chosen)
        asked = threading.Thread(target=lambda: reply.append(call("models/migration/apply", {"item_ids": chosen, "clean_api_keys": True})), daemon=True)
        asked.start()
        end = time.monotonic() + 60
        while time.monotonic() < end and asked.is_alive():
            if phase() == at:
                for pid in pids:
                    try:
                        os.kill(pid, 9)
                    except ProcessLookupError:
                        pass
                break
        hard_end()
        asked.join(20)
        print(f"    killed at {at!r}: the journal says {phase()!r}, keys still in the files {keys_in()}", flush=True)
        if phase() == at:
            return
        s.vibe("start")
        s.ready()
        print(f"    too late, once more ({reply})", flush=True)
    raise SystemExit(f"never caught at {at}")


def count():
    got, _ = call("models/sources")
    return len(got["sources"]) if isinstance(got, dict) else got


def start_without(name, away, back, seconds, confirmed=True):
    """Avibe starts while the disk is away; then it comes back and nobody touches anything."""
    old, was = length(), phase()
    away()
    began = time.monotonic()
    starting = subprocess.Popen([f"{VENV}/bin/vibe", "start"], env=s.env(), cwd=WORK, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    first = written(seconds)
    others = [written(20) for _ in range(3)] if first is not None else []
    print(f"    the start with the disk away: a chat is answered after {first} s, then {others}; the journal {phase()!r}", flush=True)
    time.sleep(max(0, seconds - (time.monotonic() - began)))
    still = phase()
    config = call("models/agents/claude/mode", {"mode": "hub"}, "PATCH")[0]  # A press on the page that saves the settings.
    saved, sources_away = str(config), count()
    back()
    returned = time.monotonic()
    while phase() not in (None, "complete") and time.monotonic() - returned < 100:
        time.sleep(0.2)
    settled = round(time.monotonic() - returned, 1) if phase() in (None, "complete") else None
    if not confirmed:
        time.sleep(60)  # Two more looks, if it still looked.
        tries = len(lines(old, "oauth_credential_validation_failed"))
        print(f"    a login that cannot be confirmed: tried {tries} times in {round(time.monotonic() - returned)} s, the journal {phase()!r}", flush=True)
        again, took = call("models/migration/apply", {"item_ids": CHOSEN[-1], "clean_api_keys": True})
        print(f"    his own press then: {took} s, {str(again)[:200]}; a chat is answered after {written(20)} s", flush=True)
        must(tries == 3 and len(lines(old, "cannot be finished")) == 1 and phase() == "exposed", f"{name}: three tries, said once, and no more")
        must("migration_recovery_pending" in str(again), f"{name}: his own press is tried and says that it is not finished")
    clean, sources_now = None, count()
    while MUST == "without" and time.monotonic() - returned < 100 and clean is None:
        clean = round(time.monotonic() - returned, 1) if keys_in() == [False, False] else None
        time.sleep(0.5)
    if first is None:
        first = f"not in {seconds}; {written(90)} after it was back"
    starting.wait(120)
    time.sleep(2)
    for line in lines(old, "Model Hub import", "Model Hub runtime recovery failed", "Event loop has not answered"):
        print("      " + line, flush=True)
    keys = keys_in()
    numbers.append(f"{name}: a chat answered after {first} s with the disk away, the import settled {settled} s after it was back, keys in the files {keys}")
    print(f"NUMBERS {s.version} {numbers[-1]}", flush=True)
    if MUST == "without":
        receipt = json.loads(journal.with_name("last-completed.json").read_text())
        owed = [each["clean_in"] for each in receipt["retained_native_ids"].values() if each.get("clean_in")]
        must(isinstance(first, float) and first < 30 and all(others) and max(others) < 10, f"{name}: Avibe starts and answers without the disk: {first} s, {others}")
        must(still in (None, "complete"), f"{name}: the import was finished while the disk was away ({still})")
        must(saved.startswith("{"), f"{name}: the settings could be saved while it was away: {saved[:120]}")
        must(clean is not None and clean < 90, f"{name}: the key on the disk is cleaned by itself {clean} s after it is back, owed now {owed}")
        must(sources_away == sources_now, f"{name}: every source is still there: {sources_away} and {sources_now}")
    if MUST == "after":
        must(isinstance(first, float) and first < 30 and all(others) and max(others) < 10, f"{name}: Avibe starts and answers without the disk: {first} s, {others}")
        must(still not in (None, "complete"), f"{name}: the import waits meanwhile ({still})")
        must(not confirmed or settled is not None and settled < 40, f"{name}: it is settled by itself {settled} s after the disk is back")
        must(keys == ([True, True] if was == "prepared" else [False, False]), f"{name}: cut at {was!r}, the keys are {'back' if was == 'prepared' else 'in the Hub'}: {keys}")
        rows, _ = scan()
        must(not isinstance(rows, str), f"{name}: the next look works: {str(rows)[:120]}")
    # For the next scene, whatever this one left.
    if phase() not in (None, "complete"):
        s.vibe("restart")
        s.ready()
        print(f"    after one more restart: {phase()!r}", flush=True)


def on_the_page():
    """The same two presses by the mouse, and what he reads."""
    from playwright.sync_api import sync_playwright

    fresh(9)
    shots = Path("shots-disk")
    shots.mkdir(exist_ok=True)
    play = sync_playwright().start().chromium.launch()

    def opened(where):
        page = play.new_page(viewport={"width": 1280, "height": 900}, locale="zh-CN")
        PAGES.append(page)
        page.goto(kit.BASE + where, wait_until="domcontentloaded")
        return page

    def read(page, name):
        page.screenshot(path=str(shots / f"page-{name}.png"))
        text = " ".join(page.evaluate("[...document.querySelectorAll('[role=dialog],[role=alert],[data-sonner-toast],[role=status]')].map(e => e.innerText).join(' | ')").split())
        print(f"    THE PAGE {name}: {text[:700]!r}", flush=True)
        return text

    first = opened("/settings/models")
    first.get_by_role("button", name=re.compile("迁移配置|Migrate config")).first.click()
    start = first.get_by_role("dialog").get_by_role("button", name=re.compile("开始迁移|Start migration"))
    first.wait_for_function("() => [...document.querySelectorAll('[role=dialog] button')].some(b => /开始迁移|Start migration/.test(b.innerText) && !b.disabled)", timeout=20_000)
    box = first.get_by_role("dialog").get_by_role("checkbox", name=re.compile("同时清理|Also remove"))
    if box.count() and not box.first.is_checked():
        box.first.click()
    read(first, "1-the disk answers")
    before = [path.read_bytes() for path in files]
    silence()
    began = time.monotonic()
    start.click()
    try:
        first.get_by_role("dialog").get_by_role("alert").wait_for(timeout=35_000)
    except Exception:  # noqa: BLE001
        pass
    refused = round(time.monotonic() - began, 1)
    says = read(first, "2-start migration while it is silent")
    must(re.search("无法安全迁移|safely migrate|could not be migrated safely|safely", says) and refused < 15, f"the page says after {refused} s that it cannot be done")
    print("    Claude Code to its own sign-in first:", str(call("models/agents/claude/mode", {"mode": "direct"}, "PATCH"))[:60], flush=True)
    second = opened("/settings/backends/claude")
    began = time.monotonic()
    second.locator("[role=radio]").first.wait_for(timeout=20_000)
    read(second, "3-the page of Claude Code")
    direct = scene.Service(kit.BASE).call("models/agents")
    mode = next((each["mode"] for each in direct["agents"] if each["backend"] == "claude"), None)
    print(f"    Claude Code runs on: {mode}", flush=True)
    if mode != "hub":
        second.locator("[role=radio]").filter(has_text=re.compile("推荐|Recommended")).first.click()
        try:
            second.get_by_role("dialog").wait_for(timeout=20_000)
            second.wait_for_timeout(1500)
        except Exception:  # noqa: BLE001
            pass
        took = round(time.monotonic() - began, 1)
        says = read(second, "4-the switch while it is silent")
        must(re.search("读不到这个项目的文件夹|read this project", says) and took < 20, f"the switch names the folder that cannot be read, after {took} s")
        must(not second.get_by_role("dialog").get_by_role("button", name=re.compile("开始迁移|Start migration")).is_enabled(), "nothing can be imported from there meanwhile")
    chatted = written(20)
    must(chatted is not None and chatted < 10, f"a chat is answered all the while: {chatted} s")
    answers()
    must([path.read_bytes() for path in files] == before, "no file was touched")
    second.close()
    time.sleep(1)
    start.click()
    try:
        first.get_by_role("dialog").wait_for(state="hidden", timeout=30_000)
    except Exception:  # noqa: BLE001
        pass
    says = read(first, "5-the same press with the disk back")
    must(not first.get_by_role("dialog").count() and keys_in() == [False, False], f"the same press works afterwards, keys in the files {keys_in()}")
    first.reload()
    first.wait_for_timeout(4000)
    first.screenshot(path=str(shots / "page-6-afterwards.png"))
    play.close()


def rest_by_the_mouse():
    """avibe-bot/avibe#7429: a new import with the disk silent takes the rest and names the project; the disk comes back, its key is listed again."""
    from playwright.sync_api import sync_playwright

    fresh(11)
    shell = s.work / "home/.zshrc"
    shell.write_text("alias ll='ls -l'\nexport DEEPSEEK_API_KEY=\"sk-inert-shell-0001\"\n")
    named = near / "opencode.json"  # Only this tells that the line holds a key.
    named.write_text(json.dumps({"provider": {"openai": {"options": {"apiKey": "{env:DEEPSEEK_API_KEY}"}}}}))
    shots = Path("shots-disk")
    shots.mkdir(exist_ok=True)
    play = sync_playwright().start().chromium.launch()
    page = play.new_page(viewport={"width": 1280, "height": 900}, locale="zh-CN")
    PAGES.append(page)
    waits, run, had = [], threading.Event(), count()

    def write():
        while not run.is_set():
            waits.append(written(60) or 999)

    def read(name):
        page.screenshot(path=str(shots / f"rest-{name}.png"))
        text = " ".join(page.evaluate("[...document.querySelectorAll('[role=dialog],[data-sonner-toast]')].map(e => e.innerText).join(' | ')").split())
        print(f"    THE PAGE {name}: {text[:800]!r}", flush=True)
        return text

    def dialog():
        page.goto(kit.BASE + "/settings/models", wait_until="domcontentloaded")
        page.get_by_role("button", name=re.compile("迁移配置")).first.click()
        page.wait_for_function("() => [...document.querySelectorAll('[role=dialog] button')].some(b => /开始迁移/.test(b.innerText) && !b.disabled)", timeout=30_000)
        box = page.get_by_role("dialog").get_by_role("checkbox", name=re.compile("同时清理"))
        if box.count() and not box.first.is_checked():
            box.first.click()

    silence()
    writing = threading.Thread(target=write, daemon=True)
    writing.start()
    began = time.monotonic()
    dialog()
    says = read("1-before the import, the disk silent")
    must("Disk" in says and "Avibe 现在读不到这个项目的文件夹。" in says, f"after {time.monotonic() - began:.1f} s the window names the project that cannot be read")
    began = time.monotonic()
    page.get_by_role("dialog").get_by_role("button", name=re.compile("开始迁移")).click()
    page.get_by_text("没有回应，里面的 Key 这次没有导入").first.wait_for(timeout=45_000)
    took = time.monotonic() - began
    says = read("2-after the import, the disk still silent")
    must("「Disk」没有回应，里面的 Key 这次没有导入。它回来以后会重新列出来。" in says and took < 25, f"after {took:.1f} s the rest is imported and he reads which project was left out")
    must(b"sk-ant-inert" not in files[0].read_bytes(), "the key of the project that answers is out of its file")
    must(count() == had + 2, f"its key and the one of the shell are in the Model Hub: {had} source(s) before, {count()} now")
    must("你终端启动文件里的 Key 这次没有清理，因为那个项目可能还在用。项目回来以后会一起列出来，那时再清理。" in says, "he reads that the line in the shell start file stayed, and why")
    must("sk-inert-shell-0001" in shell.read_text() and "DEEPSEEK" in named.read_text(), "the line really is still there, and what names it")
    page.wait_for_timeout(8000)
    must(page.get_by_role("dialog").count() == 1, "the window stays until he closes it")
    page.get_by_role("dialog").get_by_role("button", name="关闭").last.click()
    must(call("models/agents/claude/mode", {"mode": "hub"}, "PATCH")[0].__class__ is dict, "Claude Code can be set to the Model Hub with the disk silent")
    run.set()
    writing.join(70)
    must(max(waits) < 10, f"a chat was answered all the while, the longest wait {max(waits)} s in {len(waits)} messages")
    rows = scan()[0]
    must(not any(str(shell) in str(each.get("source_paths")) for each in rows if each["proposed_action"] == "import"), "with the disk silent the shell key is not offered again")
    answers()
    back = time.monotonic()
    time.sleep(2)
    must(keys_in() == [False, True], f"the key on the disk was not touched: {keys_in()}")
    disk = again = None
    while time.monotonic() - back < 150 and not again:
        paths = str([each.get("source_paths") for each in scan()[0] if each["proposed_action"] == "import"])
        disk = disk or (str(DISK) in paths and round(time.monotonic() - back, 1))
        again = str(shell) in paths and round(time.monotonic() - back, 1)
        time.sleep(1)
    must(disk and again and again < 10, f"with the disk back its key is listed after {disk} s and the shell key after {again} s, nobody pressed anything")
    dialog()
    says = read("3-the disk is back")
    must(str(DISK) in says and ".zshrc" in says and "读不到" not in says, "both stand in the window")
    page.get_by_role("dialog").get_by_role("button", name=re.compile("开始迁移")).click()
    page.get_by_role("dialog").wait_for(state="hidden", timeout=30_000)
    must(keys_in() == [False, False] and count() == had + 3, f"imported as well, the window closed by itself: keys {keys_in()}, {count()} sources")
    must(shell.read_text().startswith("alias ll='ls -l'\n") and "sk-inert" not in shell.read_text(), f"the shell line is cleaned now, his own line stays: {shell.read_text()!r}")
    must("DEEPSEEK" not in named.read_text(), "and nothing names it any more")
    numbers.append(f"a new import with the disk silent: done after {took:.1f} s, the other chat at most {max(waits)} s")
    play.close()


def pressed():
    chosen = wanted()
    before = [path.read_bytes() for path in files]
    waits, status, run = [], [], threading.Event()

    def write():
        while not run.is_set():
            waits.append(written(60) or 999)

    def ask():
        while not run.is_set():
            status.append(call("models/runtime/status")[1])
            time.sleep(0.3)

    silence()
    threads = [threading.Thread(target=each, daemon=True) for each in (write, ask)]
    for each in threads:
        each.start()
    threading.Timer(60, answers).start()
    began = time.monotonic()
    presses = {"start migration": call("models/migration/apply", {"item_ids": chosen, "clean_api_keys": True}), "the look before the switch": scan(),
               "the switch": call("models/agents/claude/mode", {"mode": "hub"}, "PATCH"), "a second press": call("models/migration/apply", {"item_ids": chosen, "clean_api_keys": True})}
    held = round(time.monotonic() - began, 1)
    for name, (got, took) in presses.items():
        if isinstance(got, list):
            got = [(each["backend"], each["proposed_action"], each.get("notes_key"), each.get("config_blocker")) for each in got]
        print(f"    silent, {name}: {took} s, {str(got)[:420]}", flush=True)
    time.sleep(max(0, 63 - (time.monotonic() - began)))
    run.set()
    for each in threads:
        each.join(70)
    numbers.append(f"presses with the disk silent: {[took for _, took in presses.values()]} s; the other chat at most {max(waits)} s ({len(waits)} messages), the service {max(status)} s")
    print(f"NUMBERS {s.version} {numbers[-1]}", flush=True)
    if MUST == "after":
        must(held < 50, f"all four came back before the disk did, after {held} s")
        must(all(isinstance(presses[name][0], str) and "409" in presses[name][0] for name in ("start migration", "a second press")), "both presses are refused")
        must(max(waits) < 10 and max(status) < 3, f"the others go on: {max(waits)} s, {max(status)} s")
        must([path.read_bytes() for path in files] == before, "no file was touched")
        must(phase() in (None, "complete"), f"nothing is left open: {phase()}")
    got, took = call("models/migration/apply", {"item_ids": chosen, "clean_api_keys": True})
    print(f"    the same press with the disk back: {took} s, {str(got)[:200]}; keys in the files {keys_in()}", flush=True)
    if MUST == "after":
        must(isinstance(got, dict) and got.get("applied") == len(chosen) and keys_in() == [False, False], "the same press works afterwards")


try:
    print(f"    a chat in the folder that answers: {written(90)} s", flush=True)
    if "page" in SCENES:
        try:
            on_the_page()
        except Exception as error:  # noqa: BLE001
            must(False, f"the page: {type(error).__name__} {str(error)[:900]}")
            subprocess.run(["sudo", "dmsetup", "resume", "silent"], capture_output=True)
            for number, page in enumerate(PAGES):
                try:
                    page.screenshot(path=f"shots-disk/page-red-{number}.png", timeout=10_000)
                    print("    ON THE PAGE:", " ".join(page.inner_text("body").split())[:900], flush=True)
                except Exception:  # noqa: BLE001
                    pass
        fresh(1)
    if "rest" in SCENES:
        try:
            rest_by_the_mouse()
        except Exception as error:  # noqa: BLE001
            must(False, f"the page: {type(error).__name__} {str(error)[:900]}")
            for number, page in enumerate(PAGES):
                page.screenshot(path=f"shots-disk/rest-red-{number}.png", timeout=10_000)
                print("    ON THE PAGE:", " ".join(page.inner_text("body").split())[:900], flush=True)
    if "press" in SCENES:
        pressed()
    if "silent" in SCENES:
        cut("exposed", 2)
        start_without("cut off behind the keys, the disk silent", silence, answers, 45)
        cut("prepared", 3)
        start_without("cut off before the first key, the disk silent", silence, answers, 45)
    if "unplugged" in SCENES:
        cut("exposed", 4)
        start_without("cut off behind the keys, the disk not plugged in", unplug, plug, 75)
    if "login" in SCENES:
        cut("exposed", 5, login=True)
        start_without("with a login, the disk silent", silence, answers, 45, confirmed=False)
        print("    the login's file:", (WORK / "home/.claude/.credentials.json").read_text()[:200] if (WORK / "home/.claude/.credentials.json").exists() else "gone", flush=True)
    got, _ = call("models/sources")
    print("    the sources at the end:", [(each.get("display_name"), each.get("kind"), (each.get("state") or {}).get("status"), (each.get("state") or {}).get("detail_key")) for each in got.get("sources", [])] if isinstance(got, dict) else got, flush=True)
except (SystemExit, Exception) as error:  # noqa: BLE001
    must(False, f"the walk did not come to its end: {type(error).__name__} {str(error)[:1500]}")
finally:
    subprocess.run(["sudo", "dmsetup", "resume", "silent"], capture_output=True)
    print("\n".join(["", *(f"NUMBERS {s.version} {each}" for each in numbers)]), flush=True)
    print(f"RESULT an import and a disk that is away, {s.version} ({MUST}): " + ("AS IT MUST" if not bad else f"RED {bad}"), flush=True)
    Path("shots-disk").mkdir(exist_ok=True)
    subprocess.run(["cp", str(log), f"shots-disk/import-{MUST}.log"])
    s.stop()
    subprocess.run(["sudo", "bash", "-c", f"umount -l {DISK}; dmsetup remove --retry silent; losetup -D; rm -f /var/tmp/silent.img"], capture_output=True)
os._exit(1 if bad and MUST != "before" else 0)
