"""The real agy inside the real Avibe: when do the eyes on words that joined a running Turn turn to "read", and when had its model them?
    VENV/bin/python inside.py WORKDIR AGY        (a stand-in Gemini on this machine, a dummy key; no account, no browser)
Service part after click-matrix/run_matrix.py of sesbzdb6jnx5d (1d349a636a)."""
import json, os, re, subprocess, sys, threading, time, urllib.error, urllib.request
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WORK, AGY, VENV = Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.executable).parent.parent
HOME, PROJECT, BASE, PORT = WORK / "avibe", WORK / "project", "http://127.0.0.1:5123", 29513
SECOND, count, had, bad = "SECONDWORDS", {}, {}, []
SCENES = {"TOOLSCENE": 4, "WRITESCENE": 3.5, "THINKSCENE": 2, "BOTHSCENE": 2}


def fill(schema, name=""):
    kind, low = str(schema.get("type", "string")).lower(), name.lower()
    if schema.get("enum"):
        return schema["enum"][0]
    if kind == "object":
        return {k: fill(v, k) for k, v in (schema.get("properties") or {}).items() if k in (schema.get("required") or [])}
    if kind in ("integer", "number", "boolean", "array"):
        return {"integer": 20000, "number": 20000, "boolean": True, "array": []}[kind]
    return "sleep 8; echo FINISHED" if "command" in low and "id" not in low else str(PROJECT) if "cwd" in low or "dir" in low else "wait"


class Gemini(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def plain(self, value):
        body = json.dumps(value).encode()
        self.send_response(200); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(body))); self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.plain({"models": [{"name": f"models/{n}", "displayName": n, "supportedGenerationMethods": ["generateContent", "streamGenerateContent"]}
                               for n in ("gemini-2.5-pro", "gemini-3-pro", "gemini-4-neon", "gemini-3-flash")]})

    def part(self, part, end=False):
        event = {"candidates": [{"content": {"role": "model", "parts": [part]}, "index": 0, **({"finishReason": "STOP"} if end else {})}],
                 "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}}
        data = f"data: {json.dumps(event)}\r\n\r\n".encode()
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n"); self.wfile.flush()

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0)).decode("utf-8", "replace")
        if "enerateContent" not in self.path:
            return self.plain({"totalTokens": 10})
        tools = [d for t in json.loads(raw).get("tools") or [] for d in t.get("functionDeclarations") or t.get("function_declarations") or []]
        scene = next((each for each in SCENES if each in raw), None)
        if tools and scene:
            count[scene] = count.get(scene, 0) + 1
            if SECOND in raw:
                had.setdefault(scene, time.monotonic())
        n = count.get(scene) if tools else None
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.send_header("transfer-encoding", "chunked"); self.end_headers()
        shell = next((d for d in tools if "command" in d["name"].lower() and "status" not in d["name"].lower()), None)
        call = shell and {"functionCall": {"name": shell["name"], "args": fill(shell.get("parameters") or shell.get("parametersJsonSchema") or {})}}
        try:
            if n == 1 and scene == "WRITESCENE":
                for i in range(8):
                    self.part({"text": f"old {i} "}, end=i == 7); time.sleep(1)
            elif n == 1 and scene == "TOOLSCENE":
                self.part(call, end=True)
            elif n == 1 and scene in ("THINKSCENE", "BOTHSCENE"):
                time.sleep(6)
                self.part(call if scene == "BOTHSCENE" else {"text": "old, late. "}, end=True)
            else:
                self.part({"text": "Done." if n else "A title"}, end=True)
            self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
        except OSError:
            pass


ENV = {**{k: os.environ[k] for k in ("LANG", "NO_PROXY") if k in os.environ}, "PATH": f"{VENV}/bin:{os.environ['PATH']}", "HOME": str(WORK / "home"), "AVIBE_HOME": str(HOME),
       **{k: "1" for k in ("VIBE_SHOW_RUNTIME_OFFLINE", "VIBE_INSTALL_SKIP_ASKILL", "VIBE_TMUX_OFFLINE", "VIBE_GIT_OFFLINE", "VIBE_RIPGREP_OFFLINE", "VIBE_VOICE_CODEC_OFFLINE", "VIBE_CLOUDFLARED_OFFLINE")},
       "VIBE_ASKILL_AUTO_UPDATE": "0", "VIBE_MODEL_HUB_ENABLED": "0", "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0"}
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(CookieJar()))


def api(path, data=None, method=None):
    method = method or ("GET" if data is None else "POST")
    headers = {"Origin": BASE, "Accept": "application/json", "Content-Type": "application/json"}
    if method != "GET":
        headers["X-Vibe-CSRF-Token"] = api("csrf-token")["csrf_token"]
    try:
        with opener.open(urllib.request.Request(f"{BASE}/api/{path}", None if data is None else json.dumps(data).encode(), headers, method=method), timeout=45) as answer:
            return json.load(answer)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{method} {path}: {error.code} {error.read()[:400]!r}") from None


def until(test, seconds, what):
    end, last = time.monotonic() + seconds, None
    while time.monotonic() < end:
        try:
            if value := test():
                return value
        except Exception as error:
            last = error
        time.sleep(0.2)
    raise SystemExit(f"BAD never: {what} ({last})")


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


def say(chat, text):
    print("    sent:", json.dumps(api(f"sessions/{chat}/messages", {"text": text, "metadata": {"client_message_id": os.urandom(8).hex()}}))[:260], flush=True)


def eyes(chat, begins):
    row = next((each for each in api(f"sessions/{chat}/messages?limit=50")["messages"] if (each["text"] or "").startswith(begins)), None)
    return "not there" if row is None else next((each for each in ("over", "waits", "read") if row.get("seen_" + each)), "taken" if row.get("seen_at") else "no eyes")


def main():
    for folder in (WORK / "home", HOME, PROJECT):
        folder.mkdir(parents=True)
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", PORT), Gemini).serve_forever, daemon=True).start()
    print("agy", subprocess.run([AGY, "--version"], capture_output=True, text=True).stdout.strip(), flush=True)
    seed = ("from config import paths; from core.services import settings; paths.ensure_data_dirs(); c = settings.default_config(); c.ui.setup_host = '127.0.0.1'; c.ui.setup_port = 5123; "
            "c.ui.open_browser = False; c.ui.steer_session_messages = True; c.setup_completed = True; c.language = 'en'; c.update.check_interval_minutes = 0; c.update.auto_update = False; "
            f"c.platforms.enabled = []; c.platforms.primary = 'avibe'; a = c.agents.antigravity; a.enabled = True; a.cli_path = {AGY!r}; a.auth_mode = 'gemini-api-key'; "
            f"a.api_key = 'dummy-gemini-key'; a.base_url = 'http://127.0.0.1:{PORT}'; c.save(paths.get_config_path())")
    subprocess.run([sys.executable, "-c", seed], env=ENV, cwd=WORK, check=True, timeout=60)
    done = subprocess.run([f"{VENV}/bin/vibe", "start"], env=ENV, cwd=WORK, capture_output=True, text=True, timeout=180)
    assert not done.returncode, done.stderr[-1500:]
    print("Avibe", until(lambda: api("version")["current"], 120, "the service"), flush=True)
    project = api("projects", {"folder_path": str(PROJECT)})
    project = project.get("project", project)["id"]
    until(lambda: api("agents", {"name": "tester", "backend": "antigravity", "model": "gemini-4-neon", "system_prompt": "Be brief."}), 60, "an Agent")
    for scene, wait in SCENES.items():
        chat = api("sessions", {"project_id": project, "agent_name": "tester", "model": "gemini-4-neon"})["id"]
        say(chat, f"{scene} please")
        try:
            until(lambda: count.get(scene), 90, f"{scene}: its model is asked")
        except SystemExit:
            print("    state:", json.dumps(api(f"sessions/{chat}/turn-state"))[:900], flush=True)
            print("    page:", json.dumps([{k: each.get(k) for k in ("author", "type", "text", "metadata")} for each in api(f"sessions/{chat}/messages?limit=20")["messages"]])[:2500], flush=True)
            raise
        time.sleep(wait)
        say(chat, f"{SECOND} please")
        begun, states = time.monotonic(), []
        while time.monotonic() - begun < 60:
            state, now = eyes(chat, SECOND), time.monotonic()
            if not states or states[-1][1] != state:
                states.append((now, state))
            if scene in had and now > had[scene] + 3:
                break
            time.sleep(0.05)
        at = {name: when for when, name in reversed(states)}
        late = at["read"] - had[scene] if "read" in at and scene in had else None
        print(f"    {scene}: its model had it after {had.get(scene, begun) - begun:.1f} s; the eyes: {[(round(when - begun, 1), name) for when, name in states]}", flush=True)
        must(late is not None and -0.3 < late < 2, f"{scene}: read when its model has it, {late if late is None else round(late, 2)} s after")
        must("waits" in at, f"{scene}: and waiting until then")
        until(lambda: api(f"sessions/{chat}/turn-state")["foreground"] == "idle", 90, "at rest")
    print("ALL OK" if not bad else f"FAILED: {len(bad)}", flush=True)
    return 1 if bad else 0


try:
    code = main()
except SystemExit as stop:
    print(stop, flush=True); code = 1
finally:
    subprocess.run([f"{VENV}/bin/vibe", "stop"], env=ENV, capture_output=True, timeout=90)
os._exit(code)
