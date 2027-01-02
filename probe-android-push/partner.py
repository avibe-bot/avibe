#!/usr/bin/env python3
"""The two Avibes of the walk, beside the phone on the same hosted machine: walnut (the newest preview) and hazel (3.3.0).

Each has its own home, program and port; nothing updates itself. Their partner has a made-up model (stub.py) that says
only what this file gives it. As steps of the workflow, before any secret is there:
  partner.py install | start | try
and after everything, however it ended, as root:
  partner.py end      both ended, their homes deleted; red unless both are known to be gone
All they start lives in one fence, a control group of the kernel: who is born in it stays in it, also when it detaches.
pushwalk.py uses the functions. From the binding on nothing of a program's output is printed anywhere."""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

sys.dont_write_bytecode = True  # Beside these files lies nothing but themselves: their sums are printed before a key is there.
from rows import once  # noqa: E402

ROOT = Path(os.environ["RUNNER_TEMP"]) / "homes"
FENCE, PROC = Path("/sys/fs/cgroup/pushwalk/homes"), Path("/proc")
HOMES = {
    "walnut": dict(tag="gh-v3.3.1rc11", wheel="avibe_os-3.3.1rc11-py3-none-any.whl", port=15123, model=18080,
                   sha="bbcf0155085c839a4e67cefac8caf200edac6f931c8899206e34d159eaaac7e1"),
    "hazel": dict(tag="v3.3.0", wheel="avibe_os-3.3.0-py3-none-any.whl", port=15223, model=18081,
                  sha="2436beb31961bb9f304dd3554bbe619aa7b14b648a605d000d864a13d267ea3f"),
}
SEED = """
import os, sys
from pathlib import Path
from config.v2_config import V2Config
c = V2Config.create_default() if hasattr(V2Config, "create_default") else V2Config.default()
c.ui.setup_port = int(sys.argv[1]); c.ui.open_browser = False
c.update.auto_update = False; c.update.check_interval_minutes = 0
c.setup_completed = True  # Else the phone meets the first setup in place of the partner's chat.
c.save(Path(os.environ["AVIBE_HOME"]) / "config" / "config.json")
"""


def env(home: str) -> dict[str, str]:
    here = ROOT / home
    kept = {name: value for name, value in os.environ.items() if name in ("LANG", "TMPDIR")}
    return {**kept, "HOME": str(here / "user"), "AVIBE_HOME": str(here / "avibe"), "PATH": f"{here}/venv/bin:{os.environ['PATH']}"}


def enter() -> None:
    """Between fork and exec: the child goes into the fence itself. If it cannot, the program is not started at all."""
    gate = os.open(FENCE / "cgroup.procs", os.O_WRONLY)
    os.write(gate, b"0")
    os.close(gate)


def run(home: str, *args: str, stdin: str | None = None, timeout: int = 240) -> subprocess.CompletedProcess:
    """In the fence, and in a session of its own: in the walk's own group worker.sh suffers nobody without the walk's mark."""
    return subprocess.run([str(ROOT / home / "venv/bin" / args[0]), *args[1:]], env=env(home), input=stdin, text=True, capture_output=True, timeout=timeout,
                          start_new_session=True, preexec_fn=enter)


def rows(home: str, query: str, *values: object) -> list[tuple]:
    with sqlite3.connect(f"file:{ROOT / home}/avibe/state/vibe.sqlite?mode=ro", uri=True, timeout=20) as base:
        return base.execute(query, values).fetchall()


# --- before any secret is there ------------------------------------------------------------------------------------
def install() -> None:
    for home, facts in HOMES.items():
        here = ROOT / home
        (here / "user").mkdir(parents=True)
        (here / "avibe").mkdir()
        file = here / facts["wheel"]
        subprocess.run(["curl", "-fsSL", "--retry", "3", "-o", str(file), f"https://dl.avibe.bot/releases/{facts['tag']}/{facts['wheel']}"], check=True)
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        print(f"{home}: {facts['wheel']} {digest}", flush=True)
        if digest != facts["sha"]:
            raise SystemExit("another file than the one named")
        subprocess.run(["uv", "venv", "-q", "--python", "3.12", str(here / "venv")], check=True)
        subprocess.run(["uv", "pip", "install", "-q", "--python", str(here / "venv/bin/python"), str(file)], check=True)
        run(home, "python", "-c", SEED, str(facts["port"])).check_returncode()


def start() -> None:
    for home, facts in HOMES.items():
        subprocess.Popen([sys.executable, str(Path(__file__).parent / "stub.py"), str(facts["model"]), str(ROOT / home / "next"), str(ROOT / home / "stub.log")],
                         env=env(home), start_new_session=True, preexec_fn=enter, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        run(home, "vibe", "start", timeout=300).check_returncode()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(CookieJar()))
        base = f"http://127.0.0.1:{facts['port']}"
        for _ in range(90):
            try:
                token = json.load(opener.open(base + "/api/csrf-token", timeout=10))["csrf_token"]
                break
            except OSError:
                time.sleep(2)

        def ask(method: str, path: str, payload: object = None, base: str = base, token: str = token, opener=opener) -> dict:
            data = None if payload is None else json.dumps(payload).encode()
            request = urllib.request.Request(base + path, method=method, data=data, headers={"Content-Type": "application/json", "X-Vibe-CSRF-Token": token, "Origin": base})
            return json.load(opener.open(request, timeout=150))

        if ask("GET", "/api/config")["setup_state"]["needs_setup"] is not False:
            raise SystemExit(f"{home} would show the first setup")
        ask("POST", "/api/models/runtime/start")
        source = ask("POST", "/api/models/sources", dict(kind="api_key", vendor="custom", display_name="Made up", key="made-up-key-0001",
                                                         base_url=f"http://127.0.0.1:{facts['model']}/v1", protocol="openai_chat"))["source"]
        there = ask("GET", "/api/models/agents/vibey/models")["agent"].get("catalog_models") or []
        ask("PUT", "/api/models/agents/vibey/models", dict(baseline=there, models=[*there, dict(id="made-up", origin="manual")]))
        ask("PUT", "/api/models/agents/vibey/chain?model=made-up", dict(hops=[dict(source_id=source["id"], model_id="made-up")]))
        run(home, "vibe", "agent", "update", "vibey", "--model", "made-up").check_returncode()
        # The partner's chat exists only once somebody has written to it.
        run(home, "vibe", "send", "main", "--json", stdin="Hello.\n").check_returncode()
        for _ in range(120):
            if rows(home, "select 1 from messages where session_id='ses_main' and type='result'"):
                break
            time.sleep(1)
        print(f"{home}: runs, and its partner has a made-up model", flush=True)


def attempt() -> None:
    for home in HOMES:
        number = say(home, "TRY 1")
        changed = number is not None and change(home, number, "TRY 2")
        print(f"{home}: the partner {'says and changes' if changed else 'CANNOT say or change'} a message", flush=True)
        if not changed:
            raise SystemExit(1)
        # Without a key and without a terminal: the command must ask standard input and end there, before it calls anybody.
        asked = json.loads(run(home, "vibe", "remote", "pair", "--json", stdin="", timeout=60).stdout)
        if asked.get("error") != "missing_pairing_key" or status(home).get("paired") is not False:
            raise SystemExit(f"{home} does not take its key from standard input, or is bound already")
        print(f"{home}: takes its key from standard input, and is bound to nobody", flush=True)


# --- what the partner says -----------------------------------------------------------------------------------------
def turn(home: str, command: str, wanted: str, seconds: int = 60) -> bool:
    """One Turn in which the partner runs COMMAND. A Watch wakes it: nobody waits for a final answer then, so it speaks with
    `vibe send`, and no word of the user stands below what it changes later. True once WANTED stands in its chat."""
    (ROOT / home / "next").write_text(command)
    if run(home, "vibe", "watch", "add", "--name", "walk", "--session-id", "ses_main", "--message", "Go on.", "--shell", "true").returncode:
        return False
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if rows(home, "select 1 from messages where session_id='ses_main' and author='agent' and content_text like ?", wanted + "%"):
            return True
        time.sleep(0.3)
    return False


def say(home: str, words: str) -> int | None:
    """The partner writes WORDS and the second into its chat with the user. The message's number there."""
    file = ROOT / home / "said"
    file.unlink(missing_ok=True)
    if not turn(home, f"""printf '{words} %s\\n' "$(date +%s)" | vibe send main --json > {file}""", words + " "):
        return None
    for _ in range(20):
        try:
            return json.loads(file.read_text())["number"]
        except (OSError, ValueError):
            time.sleep(0.3)
    return None


def change(home: str, number: int, words: str) -> bool:
    """The same message gets WORDS and the second in place of what it said."""
    return turn(home, f"""printf '{words} %s\\n' "$(date +%s)" | vibe send --edit main/{number} --json > /dev/null""", words + " ")


# --- bound to avibe.bot --------------------------------------------------------------------------------------------
def bind(home: str, key: str) -> bool:
    """The key goes in on standard input. What the command says stays here."""
    return run(home, "vibe", "remote", "pair", "--json", stdin=key + "\n", timeout=300).returncode == 0


def waits_for_key(home: str, seconds: float) -> bool:
    """Of a dry run: the program that binds lives for SECONDS and waits for its key. Then it gets none, and calls nobody."""
    asked = subprocess.Popen([str(ROOT / home / "venv/bin/vibe"), "remote", "pair", "--json"], env=env(home), text=True, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True, preexec_fn=enter)
    time.sleep(seconds)
    lives = asked.poll() is None
    return lives and json.loads(asked.communicate("", timeout=60)[0]).get("error") == "missing_pairing_key"


def status(home: str) -> dict:
    """What it says of itself, or nothing: only a command that ended well, with one answer of its kind and no field twice."""
    done = run(home, "vibe", "remote", "status", "--json")
    try:
        told = json.loads(done.stdout, object_pairs_hook=once)
    except ValueError:
        return {}
    good = done.returncode == 0 and type(told) is dict and told.get("ok") is True and told.get("kind") == "remote_status"
    return told if good else {}


def is_called(home: str, name: str) -> bool:
    """It is bound, and as the very Avibe whose name lay sealed beside the key."""
    told = status(home)
    return told.get("paired") is True and "binding_state" not in told and told.get("public_url") == f"https://{name}-app.avibe.bot"


def reachable(home: str, seconds: int = 180) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if status(home).get("tunnel_connected") is True:
            return True
        time.sleep(4)
    return False


def said(home: str) -> list[tuple[str, str]]:
    """What the partner has said in the walk, as its chat shows it now: id and words."""
    return rows(home, "select id, content_text from messages where session_id='ses_main' and author='agent' and content_text like 'PUSHWALK %'")


def phones(home: str) -> int:
    """How many devices this Avibe would ring."""
    return rows(home, "select count(*) from web_push_subscriptions where enabled=1")[0][0]


def went_out(home: str) -> int:
    """Messages of the walk of which the home itself noted that they were handed on. That is no proof of arrival."""
    noted = rows(home, "select value_json from state_meta where key='web_push.recent_delivery_dispositions'")
    sent = {entry.get("message_id") for entry in json.loads(noted[0][0]) if entry.get("disposition") == "sent"} if noted else set()
    ours = {row[0] for row in rows(home, "select id from messages where session_id='ses_main' and content_text like 'PUSHWALK %'")}
    return len(sent & ours)


# --- the end -------------------------------------------------------------------------------------------------------
def closed() -> bool:
    """The kernel takes a fence away only when nobody is in it, also nobody in a fence made inside it. Then nobody can enter any more."""
    try:
        for place, _, _ in os.walk(FENCE, topdown=False):
            os.rmdir(place)
    except OSError:
        return False
    return not FENCE.exists()


def below(place: str) -> bool:
    path = Path(place.removesuffix(" (deleted)"))
    return path == ROOT or ROOT in path.parents


def ended(entry: Path) -> bool:
    try:
        return (entry / "stat").read_text().rpartition(")")[2].split()[0] in "ZX"
    except (FileNotFoundError, ProcessLookupError):
        return not entry.exists()


def places(entry: Path) -> list[str]:
    """Its home, its work and its program. A thread of the kernel has none of them, and its flag says that it is one."""
    if int((entry / "stat").read_text().rpartition(")")[2].split()[6]) & 0x00200000:
        return []
    homes = [line.partition(b"=")[2].decode(errors="replace") for line in (entry / "environ").read_bytes().split(b"\0")
             if line.startswith((b"HOME=", b"AVIBE_HOME="))]
    return [*homes, os.readlink(entry / "cwd"), os.readlink(entry / "exe")]


def outside() -> int:
    """How many processes of this machine have their home, their work or their program in the homes' folder. Asked when the
    fence is gone, so each of them got out of it. They are only counted: nobody is ever signalled by a number. Needs root,
    which can read every process. What cannot be read is asked again, and only a process that has ended is left out."""
    found = 0
    for entry in PROC.iterdir():
        if not entry.name.isdigit():
            continue
        for _ in range(10):
            if ended(entry):
                break
            try:
                found += any(map(below, places(entry)))
                break
            except (OSError, ValueError, IndexError):
                time.sleep(0.1)
        else:
            if not ended(entry):
                raise SystemExit("a process that lives cannot be read, so it is not known whether it is one of the homes'")
    return found


def end(patience: float = 30) -> None:
    """Everything in the fence is ended by the kernel in one stroke. The folder goes only when nobody is left, else it stays as evidence."""
    if not FENCE.exists():
        if ROOT.exists():
            raise SystemExit("there are homes without a fence, so it is not known who runs in them")
        return print("nothing was started", flush=True)
    until = time.monotonic() + patience
    (FENCE / "cgroup.kill").write_text("1")
    while not closed():
        if time.monotonic() > until:
            raise SystemExit("somebody is still in the fence; the homes are NOT deleted")
        time.sleep(0.5)
    if left := outside():
        raise SystemExit(f"{left} processes of the homes are outside the fence; the homes are NOT deleted")
    shutil.rmtree(ROOT)
    if ROOT.exists() or FENCE.exists() or outside():
        raise SystemExit("after the deletion something of the homes is there again")
    print("both homes have ended and are deleted", flush=True)


if __name__ == "__main__":
    {"install": install, "start": start, "try": attempt, "end": end}[sys.argv[1]]()
