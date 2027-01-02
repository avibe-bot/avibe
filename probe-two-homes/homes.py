#!/usr/bin/env python3
"""Two Avibes side by side on one hosted machine, each with its own home, program and port: walnut (the newest preview) and hazel (3.3.0).
homes.py install | start | words | look      No account, no model. Everything here is made up, so all of it may be printed."""
import hashlib, json, os, sqlite3, subprocess, sys, time, urllib.request
from pathlib import Path

ROOT = Path(os.environ["HOMES_ROOT"])
HOMES = {
    "walnut": dict(tag="gh-v3.3.1rc11", wheel="avibe_os-3.3.1rc11-py3-none-any.whl", sha="bbcf0155085c839a4e67cefac8caf200edac6f931c8899206e34d159eaaac7e1", port=15123),
    "hazel": dict(tag="v3.3.0", wheel="avibe_os-3.3.0-py3-none-any.whl", sha="", port=15223),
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
    return {**keep, "HOME": str(home / "user"), "AVIBE_HOME": str(home / "avibe"), **more}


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


def words():
    for name in HOMES:
        bots = run(name, "vibe", "bot", "list", "--json") ; del bots
        with db(name) as c:
            tables = [r[0] for r in c.execute("select name from sqlite_master where type='table'")]; print(f"[{name}] tables {len(tables)}")
            rows = c.execute("select id, agent_name, status from agent_sessions limit 10").fetchall() if "agent_sessions" in tables else []; print(f"[{name}] sessions {rows}")
        for session in [r[0] for r in rows][:2] or ["main"]:
            first = run(name, "vibe", "send", session, "--json", stdin=f"PUSHWALK 1 {int(time.time())}\n", AVIBE_SESSION_ID=session)
            try: number = json.loads(first.stdout.strip().splitlines()[-1])["number"]
            except (ValueError, KeyError, IndexError): continue
            run(name, "vibe", "send", "--edit", f"{session}/{number}", "--json", stdin=f"PUSHWALK 11 {int(time.time())}\n", AVIBE_SESSION_ID=session)
        with db(name) as c:
            cols = [r[1] for r in c.execute("pragma table_info(messages)")]; print(f"[{name}] messages columns {cols}")
            pick = [x for x in ("id", "session_id", "type", "author", "author_type", "content_text", "created_at") if x in cols]
            for r in c.execute(f"select {','.join(pick)} from messages order by rowid desc limit 6"): print(f"[{name}] message {str(r)[:300]}")


def look():
    for name in HOMES:
        for log in sorted((ROOT / name / "avibe").rglob("*.log"))[:8]: print(f"== {log}\n{log.read_text(errors='replace')[-1500:]}")
    print(subprocess.run("free -m; ps -eo rss,args --sort=-rss | head -12 | cut -c1-150; nproc", shell=True, capture_output=True, text=True).stdout)


{"install": install, "start": start, "words": words, "look": look}[sys.argv[1]]()
