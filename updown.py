"""The program layer in the installed, signed App on a hosted Mac: nothing of ours is changed in it.

in/keys.json            the root's real word, from master
in/a, in/b              two rehearsed layers (index.json, layer.zip, layer.json), a before b
in/withdraw/index.json  a person's signed word that withdraws b
in/stop/index.json      a person's signed `stop`, newer than the withdrawal
"""
import base64, contextlib, http.client, http.server, json, os, plistlib, re, shutil, signal, subprocess, threading, time, traceback
from pathlib import Path

TAG = os.environ["TAG"]; UP = os.environ["UP"]; PLAIN = os.environ.get("PLAIN") == "1";  # PLAIN: no small update, a rehearsal of the way itself
IN = Path(os.environ["IN"]).resolve(); W = Path(os.environ["RUNNER_TEMP"]).resolve() / "app"; OUT = Path(os.environ["RUNNER_TEMP"]) / "evidence"
OUT.mkdir(parents=True, exist_ok=True); W.mkdir(parents=True); R = {}; PORT, WEB = 5123, 47813
PAIRED = os.environ.get("PAIRED") == "1"; ONE = True; HOSTS = [h for h in (os.environ.get("ADDRESS", "").split("://")[-1].strip("/"),) if h]
def red(text):
    for h in HOSTS: text = text.replace(h, "<address>").replace(h.split(".")[0], "<name>")
    return text
def note(k, v): R[k] = v; print(k, red(json.dumps(v)), flush=True); (OUT / "result.json").write_text(red(json.dumps(R, indent=1)))
def run(*a, check=True, **kw):
    r = subprocess.run([str(x) for x in a], capture_output=True, text=True, timeout=600, **kw)
    if check and r.returncode: raise SystemExit(f"{a[:4]} -> {r.returncode}\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}")
    return r
said = lambda p: json.loads(base64.b64decode(json.loads(Path(p).read_bytes())["payload"]))

def main():
    a = said(IN / "a/index.json"); b = a if ONE else said(IN / "b/index.json"); A, B = a["layer"], b["layer"]
    note("layers", [[x["version"], x["name"], s["sequence"]] for x, s in ((A, a), (B, b))])
    note("words", {k: [said(IN / k / "index.json")[n] for n in ("sequence", "by", "hold", "withdrawn")] for k in ("withdraw", "stop") if (IN / k / "index.json").exists()})
    served = W / "web/program"; (served / "layers").mkdir(parents=True)
    shutil.copy(IN / "keys.json", served / "keys.json")
    for k, x in (("a", A), ("b", B))[: 1 if ONE else 2]:
        for s in ("zip", "json"): shutil.copy(IN / k / f"layer.{s}", served / f"layers/{x['name']}.{s}")
    def say(k): shutil.copy(IN / k / "index.json", served / "index.part"); os.replace(served / "index.part", served / "index.json")
    H = type("H", (http.server.SimpleHTTPRequestHandler,), {"log_message": lambda *_: None})
    threading.Thread(target=http.server.ThreadingHTTPServer(("127.0.0.1", WEB), lambda *x: H(*x, directory=str(W / "web"))).serve_forever, daemon=True).start()

    dmg = next((IN / "old").glob("*.dmg")); mount = W / "mount"; mount.mkdir(); app = W / "Avibe.app"
    run("codesign", "--verify", "--strict", dmg); run("hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mount, dmg)
    try: run("ditto", mount / "Avibe.app", app)
    finally: run("hdiutil", "detach", mount)
    run("codesign", "--verify", "--deep", "--strict", app); run("spctl", "--assess", "--type", "execute", app)
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes()); note("app", [TAG, info["CFBundleShortVersionString"], re.findall("TeamIdentifier=.*", run("codesign", "-dv", app).stderr)])
    note("free_gb", shutil.disk_usage(W).free >> 30)
    new, old = W / "new.app", W / "old.app"; run("ditto", app, old); more = next((IN / "up").glob("*.dmg")); run("codesign", "--verify", "--strict", more); run("hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mount, more)
    try: run("ditto", mount / "Avibe.app", new)
    finally: run("hdiutil", "detach", mount)
    run("codesign", "--verify", "--deep", "--strict", new); short = lambda x: plistlib.loads((x / "Contents/Info.plist").read_bytes())["CFBundleShortVersionString"]; NEW = short(new).replace("-rc.", "rc"); note("up", [UP, short(new), NEW])
    home, state = W / "home", W / "state"; env = {k: os.environ[k] for k in ("PATH", "LANG", "LOGNAME", "USER") if k in os.environ}
    for k, p in {"HOME": home, "AVIBE_HOME": state, "TMPDIR": W / "tmp"}.items(): p.mkdir(); env[k] = str(p)
    env["AVIBE_PROGRAM_LAYER_URL"] = f"http://127.0.0.1:{WEB}/program"
    data = home / "Library/Application Support/bot.avibe.desktop"; prog = data / "program"
    shell = lambda: subprocess.Popen([app / "Contents/MacOS" / info["CFBundleExecutable"]], env=env, cwd=W, stdin=subprocess.DEVNULL, stdout=(OUT / "app.log").open("a"), stderr=subprocess.STDOUT)
    proc = shell()

    def ask(path, method="GET", body=None, headers=()):
        k = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20)
        try:
            k.request(method, path, body, {"Host": f"127.0.0.1:{PORT}", **dict(headers)}); r = k.getresponse(); return r.status, r.read(), r.headers
        finally: k.close()
    def post(path, value):
        h = ask("/api/csrf-token")[2]; c = next(x.split(";")[0] for x in h.get_all("Set-Cookie") if "csrf" in x.lower())
        s, body, _ = ask(path, "POST", json.dumps(value), {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{PORT}", "Cookie": c, "X-Vibe-CSRF-Token": c.split("=", 1)[1]}); return s, body.decode()[:300]
    version = lambda: json.loads(ask("/api/version")[1])
    def until(what, limit=240):
        end = time.monotonic() + limit; seen = None
        while time.monotonic() < end:
            try:
                seen = version()
                if what(seen): return seen
            except Exception as e: seen = repr(e)
            time.sleep(.25)
        raise SystemExit(f"never: {json.dumps(seen)[:1500]}")
    ps = lambda: [l for l in run("ps", "-axww", "-o", "pid=,command=").stdout.splitlines() if str(W) in l and "ps -axww" not in l]
    kinds = lambda: {k: sum(p in l for l in ps()) for k, p in (("service", "service_main"), ("pages", "run_ui_server"), ("jobs", "__restart-supervisor"))}
    apps = lambda: [int(l.split()[0]) for l in ps() if str(app / "Contents/MacOS") in l]
    def of(): return sorted({(re.findall(r"runtime/(?:trees.noindex/)?([0-9][^/]*)", l) or ["?"])[0] + ("+layer" if "program/layers" in l else "") for l in ps() if any(w in l for w in ("service_main", "run_ui_server"))})
    def his():
        import sqlite3
        q = sqlite3.connect(f"{(state / 'state/vibe.sqlite').as_uri()}?mode=ro", uri=True); k = json.loads((state / "config/config.json").read_text())
        try: names = [x[0] for x in q.execute("select name from sqlite_master where type='table'")]; return {"check": q.execute("pragma quick_check").fetchone()[0], "form": [x[0] for x in q.execute("select version_num from alembic_version")], "rows": {n: q.execute(f'select count(*) from "{n}"').fetchone()[0] for n in ("messages", "agent_sessions", "scopes", "agents") if n in names}, "language": k.get("language")}
        finally: q.close()
    pointer = lambda: json.loads((prog / "current.json").read_text())["layer"] if (prog / "current.json").exists() else None
    def programs():  # the service by the entry it was started with, the pages by what they answer: both have to be ONE program
        s = [(re.search(r"program/layers/([^/]+)/", l) or [0, "sealed"])[1] for l in ps() if "service_main" in l]; return s, (version().get("program_layer") or {}).get("active") or "sealed"
    shots = [0]
    def outside():
        k = http.client.HTTPSConnection(HOSTS[-1], timeout=5)
        try: k.request("GET", "/health"); return k.getresponse().status
        except Exception: return 0
        finally: k.close()
    def open_again(limit=300):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if outside() == 200: return True
            time.sleep(1)
        return False
    def shot(name):
        if PAIRED: return  # a picture could show the address
        shots[0] += 1; run("screencapture", "-x", OUT / f"{shots[0]:02}-{name}.png", check=False)
    def rests(label, expect, since, limit=240):
        whole = lambda: kinds() == {"service": 1, "pages": 1, "jobs": 0}
        v = until(lambda v: v["current"] == expect and ask("/ready")[0] == 200 and whole(), limit); s = round(time.monotonic() - since, 1); said = (v.get("program_layer") or {}).get("change"); time.sleep(4)
        note(label, {"runs": version()["current"], "s": s, "pointer": pointer(), "left": (v.get("program_layer") or {}).get("left"), "panel_said": said, "app_lives": bool(apps()), "app": short(app), "of": of(), "programs": (two := programs()), "one_program": two[0] == [two[1]], "his": his(), "ready": ((v.get("program_layer") or {}).get("ready") or {}).get("name"), "asked_at": round(time.time() - (time.monotonic() - since), 1), **({"outside_opens": open_again()} if PAIRED else {}), **kinds()}); shot(label)
        if two[0] != [two[1]]: raise SystemExit(f"A MIXTURE: the service runs {two[0]}, the pages {two[1]}")
        if PAIRED: time.sleep(25)
        if said == "changing": until(lambda v: v["program_layer"]["change"] != "changing", 330); note(label + "_panel_says_changing_for", round(time.monotonic() - since))
        return v
    ready = lambda x: until(lambda v: (v["program_layer"]["ready"] or {}).get("name") == x["name"])
    def press(x): t = time.monotonic(); s = post("/api/update/program", {"program": x["name"]}); return t, s
    try:
        sealed = until(lambda v: v.get("managed_by") == "desktop", 300)["current"]; note("sealed", sealed); shot("first"); end = time.monotonic() + 240; on = None  # refused while the database is still being made
        while (on is None or on[0] != 200) and time.monotonic() < end: time.sleep(1); on = post("/api/update/prereleases", {"enabled": True})
        note("prereleases_on", on)
        PLAIN or until(lambda v: v.get("program_layer")); note("before", {"program_layer": version().get("program_layer"), **kinds()})
        if PAIRED:
            vibe = next(p for p in (data / "runtime").rglob("bin/vibe") if p.is_file()); key = os.environ.pop("PAIRING_KEY", "")
            if not key: raise SystemExit("no key")
            d = subprocess.run([str(vibe), "remote", "pair", "--json", "--device-name", "layer-mac"], input=key + "\n", capture_output=True, text=True, timeout=300, env={**env, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, cwd=home); key = None
            url = json.loads((state / "config/config.json").read_text())["remote_access"]["vibe_cloud"].get("public_url") or ""
            if url: HOSTS.append(url.split("://")[-1].strip("/")); print("::add-mask::" + HOSTS[-1], flush=True)
            note("paired", [d.returncode, [l for l in d.stdout.splitlines() if '"error"' in l or '"ok"' in l][:4], bool(url)])
            if d.returncode or not url: raise SystemExit("pairing did not work")
            t = time.monotonic(); note("address_opens_first_time", [open_again(), round(time.monotonic() - t, 1)]); time.sleep(20)
        say("a"); t = time.monotonic(); PLAIN or ready(A); note("offered_to_ready_s", round(time.monotonic() - t, 1)); shot("offered")
        desk = [next(p for p in (data / "runtime").rglob("bin/vibe") if p.is_file())]; denv = {**env, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
        def row(name, *steps):  # a row that goes wrong does not take the others with it
            try:
                for step in steps: step()
            except BaseException as e: note(name + "_WENT_WRONG", [type(e).__name__, str(e)[:600], kinds()]); shot(name + "-wrong")
        def app_open():
            nonlocal proc
            if proc.poll() is not None: proc = shell(); time.sleep(15)
        def app_closed():
            nonlocal proc
            if proc.poll() is None: proc.terminate(); proc.wait(20)
        def fresh():  # the App is open, the sealed program runs, and a is offered as if for the first time
            app_open(); v = until(lambda v: v["program_layer"]["change"] != "changing")
            if v["current"] != sealed: run(*desk, "desktop", "program", "--back", env=denv, cwd=home, check=False); until(lambda v: v["current"] == sealed and v["program_layer"]["change"] != "changing"); time.sleep(3)
            for f in (prog / "layers").iterdir(): shutil.rmtree(f) if f.is_dir() else f.unlink()
            p = prog / "state.json"; st = json.loads(p.read_text()); say("a"); (prog / "index.json").unlink(missing_ok=True)
            p.write_text(json.dumps({**st, "failed": [], "index_sequence": 0, "index_sha256": ""})); time.sleep(7); ready(A)  # one answer of /api/version serves for 5 s
        def use(label, x): t, s = press(x); note(label + "_pressed", s); return rests(label, x["version"], t)
        def both(label): fresh(); use(label + "_first_a", A); say("b"); ready(B)  # a runs, b waits
        def cut(label, x, expect, names):  # press, and when the new program's pages are up kill what is named
            nonlocal proc
            old = {l.split()[0] for l in ps() if "run_ui_server" in l}; t, s = press(x); end = time.monotonic() + 90
            while time.monotonic() < end and not [l for l in ps() if "run_ui_server" in l and l.split()[0] not in old]: time.sleep(.02)
            hit = [l for l in ps() if any(n in l for n in names)]
            for l in hit:
                with contextlib.suppress(OSError): os.kill(int(l.split()[0]), signal.SIGKILL)
            note(label + "_at", [s[0], s[1][:60], len(hit), pointer()]); time.sleep(2)
            try: rests(label, expect, t, 200)
            except SystemExit as e:  # nobody brought it back: what a person does then is to open Avibe again
                note(label + "_alone", [str(e)[:300], kinds()]); shot(label + "-alone"); app_closed(); proc = shell(); t = time.monotonic(); rests(label + "_after_opening_again", expect, t)
        def spoiled(label, x):
            f = prog / "layers" / x["name"] / "core/controller.py"; f.write_bytes(f.read_bytes() + b"# spoiled"); t = time.monotonic()
            note(label + "_restart_asked", post("/api/control", {"action": "restart"})); time.sleep(3); rests(label, sealed, t)
        def gone(*layers):
            for x in layers: shutil.rmtree(prog / "layers" / x["name"], ignore_errors=True); (prog / f"layers/{x['name']}.json").unlink(missing_ok=True)
        def vanish(label):  # both layers go while the change runs: only a new interpreter can bring Avibe back
            t, s = press(B); end = time.monotonic() + 60
            while time.monotonic() < end:
                try: ask("/ready")
                except Exception: break
                time.sleep(.02)
            gone(A, B); rests(label, sealed, t); time.sleep(20); note(label + "_and_20_s_later", {"runs": version()["current"], **kinds()}); shot(label + "-later")
        def opened_again(label): app_open(); time.sleep(10); note(label, {"runs": version()["current"], "app_lives": proc.poll() is None, **kinds()}); shot(label)
        def close():
            for i in apps():
                with contextlib.suppress(OSError): os.kill(i, signal.SIGTERM)
            end = time.monotonic() + 40
            while apps() and time.monotonic() < end: time.sleep(.3)
            if apps(): raise SystemExit(f"the App does not close: {apps()}")
        def other(label, bundle, expect):  # a person puts the other App in its place; Avibe goes on running until the other one takes it over
            nonlocal proc
            close(); note(label + "_app_closed", [version()["current"], of(), kinds()]); shutil.rmtree(app); run("ditto", bundle, app); t = time.monotonic(); proc = shell(); rests(label, expect, t, 420)
        def itself(label):  # what he presses tonight: the App fetches the newer one, puts it in its own place and opens again
            post("/api/update/check", {}); v = until(lambda v: v.get("has_update") and v.get("latest") and v["latest"].replace("-rc.", "rc") == NEW, 600); note(label + "_offered", {k: v.get(k) for k in ("current", "latest", "phase")} | {"small": (v.get("program_layer") or {}).get("ready")}); shot(label + "-offered")
            t = time.monotonic(); note(label + "_pressed", post("/api/desktop/update/request", {"target_version": v["latest"], "confirm_interrupt": True})); rests(label, NEW, t, 900)
        def later(label, expect):
            time.sleep(75); v = version(); note(label, {"runs": v["current"], "right": v["current"] == expect, "layers": v.get("program_layer"), "pointer": pointer(), "of": of(), "programs": (two := programs()), "his": his(), **kinds()}); shot(label)
            if v["current"] != expect or two[0] != [two[1]]: raise SystemExit(f"{label}: runs {v['current']}, service {two[0]}, pages {two[1]}")
        if not PLAIN: row("1", lambda: use("1_small_update", A))
        if os.environ.get("UPRUN"): row("2", lambda: other("2_the_new_app_put_in_its_place", new, NEW), lambda: later("2_and_75_s_later", NEW))  # not public yet: nobody can fetch it
        else: row("2", lambda: itself("2_the_app_updates_itself"), lambda: later("2_and_75_s_later", NEW))
        row("3", lambda: other("3_back_on_the_old_app", old, sealed), lambda: later("3_and_75_s_later", sealed))
        if not PLAIN: row("3b", lambda: ready(A), lambda: use("3_small_update_again", A))
        row("4", lambda: other("4_the_new_app_put_in_its_place", new, NEW), lambda: later("4_and_75_s_later", NEW))
        row("history", lambda: note("history", [[h["from"], h["to"], h["why"]] for h in map(json.loads, (prog / "history.jsonl").read_text().splitlines() if (prog / "history.jsonl").exists() else [])]))
        run("codesign", "--verify", "--deep", "--strict", app); note("the_app_is_untouched", True)
    finally:
        shot("end")
        for f in (state / "logs").glob("restart-*.log" if PAIRED else "*"):
            if f.is_file(): (OUT / f.name).write_text(red(f.read_text(errors="replace")))
        if PAIRED: (OUT / "app.log").unlink(missing_ok=True)
        with contextlib.suppress(Exception): proc.terminate()
        for i in [int(l.split()[0]) for l in subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True).stdout.splitlines() if str(W) in l]:
            with contextlib.suppress(OSError): os.kill(i, signal.SIGTERM)

if __name__ == "__main__":
    try:
        main(); wrong = [k for k in R if k.endswith("_WENT_WRONG")]
        if wrong: raise SystemExit(f"rows that went wrong: {wrong}")
    except BaseException:
        R["failed"] = red(traceback.format_exc()[-6000:]); (OUT / "result.json").write_text(red(json.dumps(R, indent=1))); print(R["failed"]); raise SystemExit(1)
