#!/usr/bin/env python3
"""Two Avibes side by side on one hosted machine, each with its own home, program and port: walnut (the newest preview) and hazel (3.3.0).
homes.py install | start | model | words | look      No account, no model. Everything here is made up, so all of it may be printed."""
import hashlib, json, os, re, sqlite3, subprocess, sys, time, urllib.error, urllib.request
from pathlib import Path

ROOT = Path(os.environ["HOMES_ROOT"])
HOMES = {
    "walnut": dict(tag="gh-v3.3.1rc11", wheel="avibe_os-3.3.1rc11-py3-none-any.whl", sha="bbcf0155085c839a4e67cefac8caf200edac6f931c8899206e34d159eaaac7e1", port=15123),
    "hazel": dict(tag="v3.3.0", wheel="avibe_os-3.3.0-py3-none-any.whl", sha="2436beb31961bb9f304dd3554bbe619aa7b14b648a605d000d864a13d267ea3f", port=15223),
}
SEED = """
import os, sys
from pathlib import Path
from config.v2_config import V2Config
c = V2Config.create_default() if hasattr(V2Config, "create_default") else V2Config.default()
c.ui.setup_port = int(sys.argv[1]); c.ui.open_browser = False; c.update.auto_update = False
c.save(Path(os.environ["AVIBE_HOME"]) / "config" / "config.json")
"""


def env(name, **more):
    home = ROOT / name
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "TMPDIR")}
    return {**keep, "HOME": str(home / "user"), "AVIBE_HOME": str(home / "avibe"), "PATH": f"{home}/venv/bin:{keep['PATH']}", **more}


def run(name, *args, stdin=None, timeout=240, **more):
    done = subprocess.run([str(ROOT / name / "venv/bin" / args[0]), *args[1:]], env=env(name, **more), input=stdin, text=True, capture_output=True, timeout=timeout)
    print(f"[{name}] {' '.join(args)[:110]} -> {done.returncode}\n   {(done.stdout + done.stderr).strip()[-900:]}", flush=True)
    return done


def db(name): return sqlite3.connect(f"file:{ROOT / name}/avibe/state/vibe.sqlite?mode=ro", uri=True, timeout=20)


def install():
    for name, h in HOMES.items():
        home = ROOT / name; (home / "user").mkdir(parents=True); (home / "avibe").mkdir()
        file = home / h["wheel"]; subprocess.run(["curl", "-fsSL", "--retry", "3", "-o", str(file), f"https://dl.avibe.bot/releases/{h['tag']}/{h['wheel']}"], check=True)
        digest = hashlib.sha256(file.read_bytes()).hexdigest(); print(f"[{name}] {h['wheel']} {digest}")
        assert not h["sha"] or digest == h["sha"], "another wheel"
        subprocess.run(["uv", "venv", "-q", "--python", "3.12", str(home / "venv")], check=True)
        subprocess.run(["uv", "pip", "install", "-q", "--python", str(home / "venv/bin/python"), str(file)], check=True)
        run(name, "python", "-c", SEED, str(h["port"])).check_returncode()


def start():
    for name in HOMES:
        run(name, "vibe", "start", timeout=300)
    for name, h in HOMES.items():
        for _ in range(90):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{h['port']}/health", timeout=5) as r: print(f"[{name}] health {r.status} {r.read(300)}"); break
            except OSError: time.sleep(2)
        run(name, "vibe", "--version"); run(name, "vibe", "status")


class Api:
    """The home's own local pages' interface, as its Models page uses it."""
    def __init__(self, name):
        import http.cookiejar
        self.base = f"http://127.0.0.1:{HOMES[name]['port']}"; self.jar = http.cookiejar.CookieJar()
        self.open = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(self.jar)).open
        self.token = json.load(self.open(self.base + "/api/csrf-token", timeout=20))["csrf_token"]

    def __call__(self, method, path, payload=None):
        request = urllib.request.Request(self.base + path, method=method, data=None if payload is None else json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json", "X-Vibe-CSRF-Token": self.token, "Origin": self.base})
        try: return json.load(self.open(request, timeout=150))
        except urllib.error.HTTPError as e: raise SystemExit(f"{method} {path}: {e.code} {e.read(600)}")


def model():
    """Both partners get a made-up model that runs one command of ours in each Turn."""
    for n, name in enumerate(HOMES):
        port = 18080 + n; home = ROOT / name
        subprocess.Popen([sys.executable, str(Path(__file__).parent / "stub.py"), str(port), str(home / "next"), str(home / "stub.log")], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1); api = Api(name); api("POST", "/api/models/runtime/start")
        source = api("POST", "/api/models/sources", dict(kind="api_key", vendor="custom", display_name="Made up", base_url=f"http://127.0.0.1:{port}/v1", key="made-up-key-0001", protocol="openai_chat"))["source"]
        base = api("GET", "/api/models/agents/vibey/models")["agent"].get("catalog_models") or []
        api("PUT", "/api/models/agents/vibey/models", dict(baseline=base, models=[*base, dict(id="made-up", origin="manual")]))
        api("PUT", "/api/models/agents/vibey/chain?model=made-up", dict(hops=[dict(source_id=source["id"], model_id="made-up")]))
        run(name, "vibe", "agent", "update", "vibey", "--model", "made-up")
        # Its chat exists only once somebody has written to it.
        run(name, "vibe", "send", "main", "--json", stdin="Hello.\n")
        for _ in range(120):
            if any(r[2] == "result" for r in said(name)): break
            time.sleep(1)
        # A timer of the partner's own wakes it: no word of the user stands in the chat, and none below a message it changes.
        made = run(name, "vibe", "task", "add", "--name", "walk", "--session-id", "ses_main", "--cron", "0 0 1 1 *", "--message", "Go on.")
        text = made.stdout; (home / "task").write_text(re.search(r'"id": "([0-9a-f]{12})"', text)[1])


def said(name):
    with db(name) as c: return c.execute("select m.rowid, m.author, m.type, m.content_text, m.content_json, m.metadata_json from messages m where m.session_id='ses_main' order by m.rowid").fetchall()


def partner(name, command, mark, seconds=90):
    """One Turn of the partner in which it runs COMMAND; ends when MARK stands in its chat with the user."""
    (ROOT / name / "next").write_text(command)
    began = time.time(); run(name, "vibe", "task", "run", (ROOT / name / "task").read_text())
    while time.time() - began < seconds:
        if any(mark in str(r[3]) and r[1] == "agent" for r in said(name)): print(f"[{name}] '{mark}' stands in the chat after {time.time() - began:.1f} s", flush=True); return True
        time.sleep(0.5)
    print(f"[{name}] NOT THERE: {mark}", flush=True); return False


def words():
    for name in HOMES:
        ok = partner(name, """printf 'PUSHWALK 1 %s\\n' "$(date +%s)" | vibe send ses_main --json > "$AVIBE_HOME/said.json"; cat "$AVIBE_HOME/said.json" """, "PUSHWALK 1 ")
        file = ROOT / name / "avibe/said.json"; print(f"[{name}] said {file.read_text() if file.exists() else None}")
        if ok:
            number = json.loads(file.read_text())["number"]; time.sleep(5)
            partner(name, f"""printf 'PUSHWALK 11 %s\\n' "$(date +%s)" | vibe send --edit ses_main/{number} --json""", "PUSHWALK 11 ")
        for r in said(name): print(f"[{name}] {str(r)[:420]}")
        print((ROOT / name / "stub.log").read_text()[-2500:])


def look():
    for name in HOMES:
        for log in sorted((ROOT / name / "avibe").rglob("*.log"))[:8]: print(f"== {log}\n{log.read_text(errors='replace')[-1500:]}")
    print(subprocess.run("free -m; ps -eo rss,args --sort=-rss | head -12 | cut -c1-150; nproc", shell=True, capture_output=True, text=True).stdout)


{"install": install, "start": start, "model": model, "words": words, "look": look}[sys.argv[1]]()
