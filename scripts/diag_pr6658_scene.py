"""Hosted-macOS scene for PR #6658: unreadable stored Model Hub credentials.

    python scripts/diag_pr6658_scene.py <venv>

Runs the real Avibe service, real avault Keychain custody and the bundled
Claude Code CLI against a local Anthropic stand-in. No owner data is touched.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit

VENV = Path(sys.argv[1]).resolve()
PY = str(VENV / "bin" / "python")
VIBE = str(VENV / "bin" / "vibe")
ROOT = Path("/Users/runner/work/_temp/pr6658-scene")
if ROOT.exists():
    shutil.rmtree(ROOT)
ROOT.mkdir(parents=True)
AVIBE_HOME = ROOT / "avibe"
REAL_HOME = Path(os.environ.get("HOME") or "/Users/runner")
KEY1 = secrets.token_hex(16)
KEY2 = secrets.token_hex(16)
KEYS = {KEY1, KEY2}
MODEL = "mock-model"


def safe(text):
    return str(text).replace(KEY1, "<KEY1>").replace(KEY2, "<KEY2>")


def log(*args):
    print("SCENE", " ".join(safe(arg) for arg in args), flush=True)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


PORT = free_port()
ORIGIN = f"http://127.0.0.1:{PORT}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def allowed(self):
        auth = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        ok = self.headers.get("x-api-key") in KEYS or auth in KEYS
        if not ok:
            self.send(403, b"{}")
        return ok

    def send(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.allowed():
            return None
        if urlsplit(self.path).path.rstrip("/") == "/v1/models":
            return self.send(200, json.dumps({
                "data": [{"id": MODEL, "display_name": MODEL, "type": "model", "created_at": "2026-12-20T00:00:00Z"}],
                "has_more": False,
            }).encode())
        return self.send(404, b"{}")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not self.allowed():
            return None
        if "count_tokens" in self.path:
            return self.send(200, b'{"input_tokens": 128}')
        if not self.path.startswith("/v1/messages"):
            return self.send(404, b"{}")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        if not body.get("model") or not body.get("messages"):
            return self.send(400, json.dumps({"type": "error", "error": {
                "type": "invalid_request_error", "message": "model: Field required"}}).encode())
        events = [
            {"type": "message_start", "message": {"id": "msg_scene", "type": "message", "role": "assistant",
                                                  "model": body["model"], "content": [], "stop_reason": None,
                                                  "stop_sequence": None, "usage": {"input_tokens": 9, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Done."}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
             "usage": {"output_tokens": 8}},
            {"type": "message_stop"},
        ]
        self.send(200, "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode())


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
MODEL_PORT = server.server_address[1]

for folder in (ROOT / "tmp", ROOT / "work", AVIBE_HOME):
    folder.mkdir(parents=True, exist_ok=True)

ENV = {
    "LANG": "en_US.UTF-8",
    "TERM": "dumb",
    "PATH": f"{VENV}/bin:{os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin')}",
    "HOME": str(REAL_HOME),
    "AVIBE_HOME": str(AVIBE_HOME),
    "TMPDIR": str(ROOT / "tmp"),
    "VIBE_SHOW_RUNTIME_OFFLINE": "1",
    "VIBE_ASKILL_AUTO_UPDATE": "0",
    "VIBE_INSTALL_SKIP_ASKILL": "1",
}


def run(cmd, timeout=120, cwd=ROOT):
    return subprocess.run(cmd, env=ENV, cwd=cwd, capture_output=True, text=True, timeout=timeout)


probe = run([PY, "-c", "import claude_agent_sdk, pathlib; print(pathlib.Path(claude_agent_sdk.__file__).parent / '_bundled' / 'claude')"], timeout=40)
CLAUDE_BIN = Path(probe.stdout.strip().splitlines()[-1]) if probe.returncode == 0 and probe.stdout.strip() else None
log("claude binary", CLAUDE_BIN, "exists", bool(CLAUDE_BIN and CLAUDE_BIN.is_file()), "probe_rc", probe.returncode)
if CLAUDE_BIN is None or not CLAUDE_BIN.is_file():
    log("claude probe stderr", probe.stderr[-500:])
    raise SystemExit(1)

SEED = (
    "from config import paths; from core.services import settings; paths.ensure_data_dirs(); c = settings.default_config(); "
    f"c.ui.setup_host = '127.0.0.1'; c.ui.setup_port = {PORT}; c.ui.open_browser = False; c.setup_completed = True; c.language = 'en'; "
    "c.update.check_interval_minutes = 0; c.update.auto_update = False; c.platforms.enabled = []; c.platforms.primary = 'avibe'; "
    "c.save(paths.get_config_path())"
)
seed = run([PY, "-c", SEED], timeout=60)
if seed.returncode:
    log("seed failed", seed.returncode, seed.stderr[-400:])
    raise SystemExit(1)

service_log = ROOT / "service.log"
proc = None


def start_service():
    global proc
    with service_log.open("ab") as out:
        proc = subprocess.Popen([VIBE, "start"], env=ENV, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL)
    deadline = time.monotonic() + 120
    ready = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log("service exited", proc.returncode)
            break
        try:
            status, body = api("version", timeout=3)
            if status == 200 and body.get("current"):
                ready = True
                break
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    log("service ready", ready)
    if not ready:
        raise SystemExit(1)
    avault = REAL_HOME / ".local" / "bin" / "avault"
    deadline = time.monotonic() + 60
    while not avault.is_file() and time.monotonic() < deadline:
        time.sleep(0.3)
    log("avault installed", avault.is_file())
    deadline = time.monotonic() + 90
    controller_ready = False
    while time.monotonic() < deadline:
        try:
            check_status, _check_body = api("models/sources", timeout=5)
            if check_status == 200:
                controller_ready = True
                break
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    log("controller ready", controller_ready)
    if not controller_ready:
        raise SystemExit(1)


def stop_service():
    global proc
    if proc is not None:
        try:
            stopped = run([VIBE, "stop"], timeout=60)
            log("vibe stop rc", stopped.returncode)
        except Exception as error:
            log("vibe stop failed", type(error).__name__)
        try:
            proc.wait(timeout=15)
        except Exception:
            proc.kill()
            proc.wait(timeout=10)


cookie_jar = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
cookie_jar.addheaders = [("Origin", ORIGIN)]


def api(path, payload=None, method=None, timeout=45):
    method = method or ("GET" if payload is None else "POST")
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if method != "GET":
        csrf = api("csrf-token")[1]
        headers["X-Vibe-CSRF-Token"] = csrf["csrf_token"]
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(f"{ORIGIN}/api/{path}", data=data, headers=headers, method=method)
    try:
        with cookie_jar.open(request, timeout=timeout) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            body = json.loads(error.read() or b"{}")
        except ValueError:
            body = {"raw": "<non-json>"}
        return error.code, body


def envelopes():
    return sorted(AVIBE_HOME.rglob("*.envelope.json"))


def delete_envelopes(label):
    files = envelopes()
    log(label, "envelopes before delete", len(files), [p.name[:32] for p in files])
    for path in files:
        path.unlink(missing_ok=True)
    log(label, "envelopes after delete", len(envelopes()))


def relevant_logs(label):
    try:
        text = service_log.read_text(errors="replace")
        for path in sorted((AVIBE_HOME / "logs").glob("*.log")):
            text += "\n" + path.read_text(errors="replace")
        lines = [
            line for line in text.splitlines()
            if any(word in line for word in (
                "Model Hub credential could not be read", "credential_storage_unavailable",
                "engine_down", "credential_missing", "credential_unreadable", "engine.install_failed",
                "engine_start", "Model Hub engine", "Failed to start",
            ))
        ]
        for line in lines[-10:]:
            log(label, "log", line[:600])
    except Exception as error:
        log(label, "log read failed", type(error).__name__)


def transcript(session_id):
    status, body = api(f"sessions/{session_id}/messages?tail=1", timeout=15)
    if status != 200:
        log("transcript read failed", status, json.dumps(body)[:300])
        return []
    return body.get("messages") or []


def send_and_record(session_id, text, label, timeout=150):
    before = transcript(session_id)
    before_ids = {row.get("id") for row in before if row.get("id")}
    started = time.monotonic()
    status, body = api(f"sessions/{session_id}/messages", {"text": text}, "POST", timeout=30)
    log(label, "POST message", status, json.dumps(body if status != 202 else {"ok": True})[:300])
    if status != 202:
        return {"status": status, "elapsed": 0.0, "rows": []}
    new_rows = []
    first_chat_s = None
    deadline = started + timeout
    while time.monotonic() < deadline:
        rows = transcript(session_id)
        new_rows = [row for row in rows if row.get("id") not in before_ids]
        non_user = [
            row for row in new_rows
            if row.get("type") != "user" and str(row.get("text") or "").strip()
        ]
        if non_user:
            first_chat_s = time.monotonic() - started
            time.sleep(1.5)
            rows = transcript(session_id)
            new_rows = [row for row in rows if row.get("id") not in before_ids]
            break
        time.sleep(0.5)
    elapsed = first_chat_s if first_chat_s is not None else time.monotonic() - started
    for row in new_rows:
        shown = {key: row.get(key) for key in ("id", "type", "role", "author", "text", "created_at") if key in row}
        log(label, "chat row", json.dumps(shown, ensure_ascii=False)[:1800])
    log(label, "elapsed_s", round(elapsed, 2), "rows", len(new_rows), "first_chat_s", None if first_chat_s is None else round(first_chat_s, 2))
    if first_chat_s is None:
        log(label, "NO CHAT ROW before timeout")
    return {"status": status, "elapsed": elapsed, "rows": new_rows}


try:
    start_service()
    log("initial envelopes", len(envelopes()), "sources before", api("models/sources")[1].get("sources"))

    def create_source(name, key):
        status, body = api("models/sources", {
            "kind": "api_key",
            "vendor": "anthropic",
            "protocol": "anthropic",
            "display_name": name,
            "base_url": f"http://127.0.0.1:{MODEL_PORT}",
            "key": key,
        }, "POST", timeout=90)
        source = body.get("source") if isinstance(body, dict) else None
        log("create source", name, status, json.dumps(body if status != 201 else {"source": {"id": (source or {}).get("id"), "models": [m.get("id") for m in (source or {}).get("models", [])]}})[:700])
        if status != 201 or not isinstance(source, dict) or not source.get("id"):
            raise SystemExit(1)
        return source

    first = create_source("First", KEY1)
    second = create_source("Second", KEY2)
    log("after sources envelopes", len(envelopes()))

    status, mode_body = api("models/agents/claude/mode", {"mode": "hub"}, "PATCH")
    log("claude mode hub", status, json.dumps(mode_body)[:200])
    status, models_body = api("models/agents/claude/models")
    agent_supply = (models_body.get("agent") or {}) if isinstance(models_body, dict) else {}
    catalog = agent_supply.get("catalog_models") or []
    catalog_ids = [row.get("id") for row in catalog if isinstance(row, dict) and row.get("id")]
    log("claude catalog models", status, len(catalog_ids), catalog_ids[:8])
    menu_model = catalog_ids[0] if catalog_ids else "claude-opus-4-6"
    if menu_model not in catalog_ids:
        baseline = list(catalog)
        models = baseline + [{"id": menu_model, "display_name": menu_model, "origin": "manual"}]
        put_status, put_body = api("models/agents/claude/models", {"baseline": baseline, "models": models}, "PUT")
        log("put claude model", menu_model, put_status, json.dumps(put_body)[:300])
    chain_status, chain_body = api(
        f"models/agents/claude/chain?model={quote(menu_model)}",
        {"hops": [
            {"source_id": first["id"], "model_id": MODEL},
            {"source_id": second["id"], "model_id": MODEL},
        ]},
        "PUT",
    )
    log("claude chain", menu_model, chain_status, json.dumps(chain_body)[:400])
    if chain_status != 200:
        raise SystemExit(1)

    cfg_status, cfg = api("config")
    log("get config", cfg_status)
    cfg["agents"]["claude"]["enabled"] = True
    cfg["agents"]["claude"]["cli_path"] = str(CLAUDE_BIN)
    save_status, save_body = api("config", cfg, "POST", timeout=60)
    log("save claude cli config", save_status, json.dumps(save_body)[:300] if isinstance(save_body, dict) else "")
    if save_status != 200:
        raise SystemExit(1)

    agent_status, agent_body = api("agents", {
        "name": "scene-claude",
        "backend": "claude",
        "model": menu_model,
        "system_prompt": "Reply with the supplied response.",
    }, "POST")
    log("create assistant", agent_status, json.dumps(agent_body)[:400])
    if agent_status != 200:
        raise SystemExit(1)
    proj_status, project = api("projects", {
        "folder_path": str(ROOT / "work"), "display_name": "PR 6658 scene",
    }, "POST")
    log("create project", proj_status, json.dumps(project)[:300])
    if proj_status != 201:
        raise SystemExit(1)
    sess_status, session = api("sessions", {
        "project_id": project["id"], "agent_name": "scene-claude", "model": menu_model,
    }, "POST")
    log("create session", sess_status, json.dumps(session)[:400])
    if sess_status != 201:
        raise SystemExit(1)
    session_id = session["id"]

    stop_service()
    delete_envelopes("A")
    start_service()
    sources_status, sources_body = api("models/sources")
    log("A sources after restart", sources_status, len((sources_body or {}).get("sources") or []), "envelopes", len(envelopes()))

    result_a = send_and_record(session_id, "hello", "A")
    relevant_logs("A")

    status, body = api(f"models/sources/{first['id']}/credential", {"key": KEY1}, "PUT", timeout=90)
    log("B replace first key", status, json.dumps(body)[:700])
    status2, body2 = api(f"models/sources/{second['id']}/credential", {"key": KEY2}, "PUT", timeout=90)
    log("B replace second key", status2, json.dumps(body2)[:700])
    log("B envelopes after replaces", len(envelopes()))
    result_b = send_and_record(session_id, "hello again", "B")
    relevant_logs("B")

    delete_envelopes("C")
    status, body = api(f"models/sources/{first['id']}/credential", {"key": KEY1}, "PUT", timeout=90)
    log("C replace first while running", status, json.dumps(body)[:1200])
    log("C envelopes after failed replace", len(envelopes()))
    relevant_logs("C")

    stop_service()
    start_service()
    log("restart envelopes", len(envelopes()), "sources", len((api("models/sources")[1] or {}).get("sources") or []))
    status, body = api(f"models/sources/{first['id']}/credential", {"key": KEY1}, "PUT", timeout=90)
    log("restart replace first key", status, json.dumps(body)[:700])
    status2, body2 = api(f"models/sources/{second['id']}/credential", {"key": KEY2}, "PUT", timeout=90)
    log("restart replace second key", status2, json.dumps(body2)[:700])
    result_restart = send_and_record(session_id, "hello after restart", "RESTART")
    relevant_logs("RESTART")
    log("SUMMARY", json.dumps({
        "a_status": result_a["status"],
        "a_elapsed": round(result_a["elapsed"], 2),
        "a_rows": [{"type": r.get("type"), "text": r.get("text")} for r in result_a["rows"]],
        "b_status": result_b["status"],
        "b_rows": [{"type": r.get("type"), "text": r.get("text")} for r in result_b["rows"]],
        "restart_rows": [{"type": r.get("type"), "text": r.get("text")} for r in result_restart["rows"]],
    }, ensure_ascii=False))
finally:
    try:
        stop_service()
    except Exception as error:
        log("final stop failed", type(error).__name__)
    try:
        server.shutdown()
    except Exception:
        pass
    log("done")
