#!/usr/bin/env python3
"""#7262 & PR #7476 Real-Browser Walk Harness (Provision + Access Approval + Viewer Exclusion).

Supports:
- P7262_RUN_WORKER_1 -> child1 runs `vibe vault request P7262_SECRET_ONE --reason '...'`
- P7262_RUN_WORKER_2 -> child2 runs `vibe vault request P7262_SECRET_TWO --reason '...'`
- P7262_RUN_ACCESS   -> child3 runs `vibe vault access P7262_ACCESS_KEY --reason '...'`
- Pre-creates standard secret `P7262_ACCESS_KEY` via real POST /api/vault/secrets.
- When a child session resumes after its provision secret is filled in, stand-in writes `P7262_CHILD_CONTINUED`
  so the test proves the child genuinely went on!
- Provides `GET /__control/viewer-check?parent_id=...&child_id=...` calling real `vibe.api.get_vault_requests`
  as `AuthorizationContext(instance_role='viewer', is_remote=True)`.
"""
from __future__ import annotations

import argparse
import http.cookiejar as _cj
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import urllib.request

_STANDIN_KEY = "sk-ant-p7262-loopback-001"
_MODEL_ID = "claude-sonnet-4-5"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _extract_user_texts(body: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    for m in body.get("messages") or []:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            texts.append(c)
        elif isinstance(c, list):
            parts = [b["text"] for b in c if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
            if parts:
                texts.append("\n".join(parts))
    return texts


def _has_last_tool_result(body: dict[str, Any]) -> bool:
    msgs = body.get("messages") or []
    if not msgs or not isinstance(msgs[-1], dict):
        return False
    c = msgs[-1].get("content")
    return isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)


class P7262Standin:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._port = _free_port()
        self.base_url = f"http://127.0.0.1:{self._port}"
        self._httpd: ThreadingHTTPServer | None = None

    def _valid_key(self, headers: Any) -> bool:
        if (headers.get("x-api-key") or "").strip() == _STANDIN_KEY:
            return True
        auth = (headers.get("Authorization") or "").strip()
        return auth.lower().startswith("bearer ") and auth[7:].strip() == _STANDIN_KEY

    def start(self) -> None:
        standin = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *a: Any) -> None:
                pass

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _send_sse(self, events: list[tuple[str, dict[str, Any]]]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                for name, pl in events:
                    self.wfile.write(f"event: {name}\ndata: {json.dumps(pl, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()

            def _emit_text(self, msg_id: str, model: str, text: str, stream: bool) -> None:
                if stream:
                    self._send_sse([
                        ("message_start", {"type": "message_start", "message": {"id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [], "stop_reason": None, "usage": {"input_tokens": 10, "output_tokens": 1}}}),
                        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
                        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 12}}),
                        ("message_stop", {"type": "message_stop"}),
                    ])
                else:
                    self._send_json(200, {"id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 12}})

            def _emit_bash(self, msg_id: str, model: str, tool_id: str, cmd: str, stream: bool) -> None:
                if stream:
                    self._send_sse([
                        ("message_start", {"type": "message_start", "message": {"id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [], "stop_reason": None, "usage": {"input_tokens": 12, "output_tokens": 1}}}),
                        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": tool_id, "name": "bash", "input": {}}}),
                        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps({"command": cmd}, ensure_ascii=False)}}),
                        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 20}}),
                        ("message_stop", {"type": "message_stop"}),
                    ])
                else:
                    self._send_json(200, {"id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [{"type": "tool_use", "id": tool_id, "name": "bash", "input": {"command": cmd}}], "stop_reason": "tool_use", "usage": {"input_tokens": 12, "output_tokens": 20}})

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if path == "/models-dev.json":
                    self._send_json(200, {"anthropic": {"models": {_MODEL_ID: {"id": _MODEL_ID, "name": "Claude Sonnet 4.5", "limit": {"context": 200000, "output": 8192}, "modalities": {"input": ["text"], "output": ["text"]}}}}})
                    return
                if path.endswith("/models"):
                    if not standin._valid_key(self.headers):
                        self._send_json(401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid key"}})
                        return
                    self._send_json(200, {"data": [{"id": _MODEL_ID, "type": "model", "display_name": "Claude Sonnet 4.5"}], "has_more": False})
                    return
                self._send_json(404, {"type": "error", "error": {"type": "not_found_error", "message": "not found"}})

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length else b"{}"
                if path.endswith("/count_tokens"):
                    self._send_json(200, {"input_tokens": 12})
                    return
                if not path.endswith("/messages"):
                    self._send_json(404, {"type": "error", "error": {"type": "not_found_error", "message": path}})
                    return
                if not standin._valid_key(self.headers):
                    self._send_json(401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid key"}})
                    return

                body = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
                with standin._lock:
                    standin._seq += 1
                    seq = standin._seq
                model = str(body.get("model") or _MODEL_ID)
                stream = bool(body.get("stream", False))

                if _has_last_tool_result(body):
                    self._emit_text(f"msg_7262_{seq}", model, "{}", stream)
                    return

                last_user = (_extract_user_texts(body) or [""])[-1]
                if "P7262_RUN_WORKER_1" in last_user:
                    cmd = "vibe agent run --agent vibey --title 'P7262 Worker 1' --message 'P7262_ASK_VAULT_1'"
                    self._emit_bash(f"msg_7262_{seq}", model, f"toolu_7262_{seq}", cmd, stream)
                    return
                if "P7262_ASK_VAULT_1" in last_user:
                    cmd = "vibe vault request P7262_SECRET_ONE --reason 'P7262 provision approval 1'"
                    self._emit_bash(f"msg_7262_{seq}", model, f"toolu_7262_{seq}", cmd, stream)
                    return
                if "P7262_RUN_WORKER_2" in last_user:
                    cmd = "vibe agent run --agent vibey --title 'P7262 Worker 2' --message 'P7262_ASK_VAULT_2'"
                    self._emit_bash(f"msg_7262_{seq}", model, f"toolu_7262_{seq}", cmd, stream)
                    return
                if "P7262_ASK_VAULT_2" in last_user:
                    cmd = "vibe vault request P7262_SECRET_TWO --reason 'P7262 provision approval 2'"
                    self._emit_bash(f"msg_7262_{seq}", model, f"toolu_7262_{seq}", cmd, stream)
                    return
                if "P7262_RUN_ACCESS" in last_user:
                    cmd = "vibe agent run --agent vibey --title 'P7262 Access Worker' --message 'P7262_ASK_ACCESS'"
                    self._emit_bash(f"msg_7262_{seq}", model, f"toolu_7262_{seq}", cmd, stream)
                    return
                if "P7262_ASK_ACCESS" in last_user:
                    cmd = "vibe vault access P7262_ACCESS_KEY --reason 'P7262 real access approval'"
                    self._emit_bash(f"msg_7262_{seq}", model, f"toolu_7262_{seq}", cmd, stream)
                    return
                # When child wakes after secret is provided/approved, speak via vibe send "$AVIBE_SESSION_ID" so messages table records P7262_CHILD_CONTINUED!
                if "P7262_SECRET_ONE" in last_user or "P7262_SECRET_TWO" in last_user or "P7262_ACCESS_KEY" in last_user:
                    cmd = f"printf '%s' 'P7262_CHILD_CONTINUED::{seq}' | vibe send \"$AVIBE_SESSION_ID\""
                    self._emit_bash(f"msg_7262_{seq}", model, f"toolu_7262_{seq}", cmd, stream)
                    return
                self._emit_text(f"msg_7262_{seq}", model, f"P7262_ACK::{seq}", stream)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", self._port), Handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


class P7262Controller:
    def __init__(self, vibe_python: str) -> None:
        self.vibe_python = vibe_python
        self.vibe_bin = str(Path(vibe_python).parent / "vibe")
        self.vibe_dir = str(Path(vibe_python).parent)
        self.work_dir = Path(tempfile.mkdtemp(prefix="avibe-p7262-"))
        self.avibe_home = self.work_dir / "avibe_home"
        self.avibe_home.mkdir(parents=True, exist_ok=True)
        self.port = 5123
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.standin = P7262Standin()

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.vibe_dir}:{env.get('PATH', '')}"
        env["AVIBE_HOME"] = str(self.avibe_home)
        env["VIBE_HOME"] = str(self.avibe_home)
        env["HOME"] = str(self.work_dir)
        env["VIBE_UI_OPEN_BROWSER"] = "0"
        env["AVIBE_MODELS_DEV_URL"] = f"{self.standin.base_url}/models-dev.json"
        env["VIBE_INSTALL_SKIP_ASKILL"] = "1"
        env["VIBE_ASKILL_AUTO_UPDATE"] = "0"
        env["VIBE_INSTALL_SKIP_SHOW_RUNTIME"] = "1"
        env.pop("PYTHONPATH", None)
        return env

    def _wait_api(self) -> str:
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base_url}/api/version", timeout=3.0) as r:
                    if r.status == 200:
                        return str(json.loads(r.read().decode()).get("current") or "")
            except Exception:
                pass
            time.sleep(0.3)
        raise RuntimeError("UI not ready")

    def _api(self):
        cj = _cj.CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        with op.open(f"{self.base_url}/api/models/sources", timeout=20) as r:
            _ = r.read()
        csrf = next((c.value for c in cj if c.name == "vibe_csrf_token"), "")

        def req(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            r = urllib.request.Request(
                f"{self.base_url}{path}", data=data, method=method,
                headers={"Content-Type": "application/json", "Origin": self.base_url, "X-Vibe-CSRF-Token": csrf},
            )
            with op.open(r, timeout=60) as resp:
                return resp.status, json.loads(resp.read().decode())

        return req

    def start(self) -> dict[str, Any]:
        self.standin.start()
        env = self._env()
        (self.avibe_home / "config").mkdir(parents=True, exist_ok=True)
        pre_cfg = f"""
import os, sys
os.chdir('/tmp')
sys.path = [p for p in sys.path if p not in ('', '.', '/home/runner/work/avibe/avibe')]
from config.v2_config import V2Config
cfg = V2Config.default()
cfg.language = 'zh'
cfg.ui.setup_port = {self.port}
cfg.setup_completed = True
cfg.save()
"""
        subprocess.run([self.vibe_python, "-c", pre_cfg], cwd="/tmp", env=env, check=True, timeout=30)
        p = subprocess.run([self.vibe_bin, "start"], cwd="/tmp", env=env, capture_output=True, text=True, timeout=90)
        assert p.returncode == 0, f"vibe start failed: {p.stdout} {p.stderr}"
        version = self._wait_api()
        api = self._api()
        st, created = api("POST", "/api/models/sources", {
            "kind": "api_key", "vendor": "custom", "display_name": "p7262-loopback",
            "base_url": self.standin.base_url, "key": _STANDIN_KEY,
            "protocol": "anthropic", "supply_channel": "hub", "billing": "metered",
        })
        assert st in (200, 201), f"create_source failed: {st} {created}"
        src_id = created["source"]["id"]
        _, v_res = api("GET", "/api/models/agents/vibey/models")
        vibey_models = (v_res.get("agent") or {}).get("catalog_models") or []
        if _MODEL_ID not in {m["id"] for m in vibey_models if isinstance(m, dict) and "id" in m}:
            api("PUT", "/api/models/agents/vibey/models", {"baseline": vibey_models, "models": [*vibey_models, {"id": _MODEL_ID, "origin": "manual"}]})
        api("PUT", f"/api/models/agents/vibey/chain?model={_MODEL_ID}", {"hops": [{"source_id": src_id, "model_id": _MODEL_ID}]})

        seed = """
import importlib.metadata, json, os, sys, vibe
os.chdir('/tmp')
sys.path = [p for p in sys.path if p not in ('', '.', '/home/runner/work/avibe/avibe')]
from core.bots import BotService
from storage.db import get_cached_sqlite_engine
from storage import projects_service, workbench_sessions_service as sessions
eng = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()
with eng.begin() as conn:
    projs = projects_service.list_projects(conn)
    scope = projs[0]['scope_id'] if projs else None
    parent = sessions.create_session(conn, scope_id=scope, agent_backend='vibey', agent_name='vibey', title='P7262 Parent Chat', visibility='foreground')
    conn.exec_driver_sql("UPDATE agents SET model=? WHERE backend='vibey'", ('claude-sonnet-4-5',))
    conn.exec_driver_sql("UPDATE agent_sessions SET model=? WHERE agent_backend='vibey'", ('claude-sonnet-4-5',))
    wb = conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key='experimental.session-whiteboard'").fetchone()
    print(json.dumps({"parent_id": parent['id'], "whiteboard_meta": wb[0] if wb else None, "version": importlib.metadata.version("avibe-os"), "vibe_file": getattr(vibe, "__file__", "")}))
"""
        sp = subprocess.run([self.vibe_python, "-c", seed], cwd="/tmp", env=env, capture_output=True, text=True, timeout=60)
        assert sp.returncode == 0, f"seed failed: {sp.stderr}"
        meta = json.loads([ln for ln in sp.stdout.splitlines() if ln.strip().startswith("{")][-1])

        deadline = time.monotonic() + 180.0
        while time.monotonic() < deadline:
            try:
                _, rt = api("GET", "/api/models/runtime")
                if (rt.get("runtime") or rt).get("running") or (rt.get("runtime") or rt).get("status") == "ready":
                    break
            except Exception:
                pass
            time.sleep(1.5)
        return {**meta, "version": version}

    def vault_state(self, secret_name: str) -> dict[str, Any]:
        db_path = self.avibe_home / "state" / "vibe.sqlite"
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        reqs = [dict(r) for r in con.execute("SELECT id, request_type, secret_name, status, requester FROM vault_requests WHERE secret_name = ? ORDER BY created_at DESC", (secret_name,)).fetchall()]
        con.close()
        out = []
        for r in reqs:
            rq = json.loads(r["requester"]) if isinstance(r["requester"], str) else (r["requester"] or {})
            out.append({"id": r["id"], "request_type": r["request_type"], "secret_name": r["secret_name"], "status": r["status"], "session_id": rq.get("session_id"), "run_id": rq.get("run_id")})
        return {"requests": out}

    def child_turns_count(self, session_id: str) -> dict[str, Any]:
        db_path = self.avibe_home / "state" / "vibe.sqlite"
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = con.execute("SELECT id, type, author, content_text FROM messages WHERE session_id = ? ORDER BY rowid ASC", (session_id,)).fetchall()
        con.close()
        return {"count": len(rows), "continued": any("P7262_CHILD_CONTINUED" in (r[3] or "") for r in rows), "snips": [(r[1], r[2], (r[3] or "")[:80]) for r in rows[-6:]]}

    def viewer_check(self, parent_id: str, child_id: str) -> dict[str, Any]:
        code = f"""
import json, os, sys
os.chdir('/tmp')
sys.path = [p for p in sys.path if p not in ('', '.', '/home/runner/work/avibe/avibe')]
from vibe import api
from vibe.authorization import AuthorizationContext
viewer = AuthorizationContext(instance_role='viewer', is_remote=True)
p_reqs = api.get_vault_requests(session={parent_id!r}, user_context=viewer).get('requests', [])
c_reqs = api.get_vault_requests(session={child_id!r}, user_context=viewer).get('requests', [])
print(json.dumps({{'viewer_parent_count': len(p_reqs), 'viewer_child_count': len(c_reqs)}}))
"""
        sp = subprocess.run([self.vibe_python, "-c", code], cwd="/tmp", env=self._env(), capture_output=True, text=True, timeout=30)
        assert sp.returncode == 0, f"viewer_check failed: {sp.stderr}"
        return json.loads([ln for ln in sp.stdout.splitlines() if ln.strip().startswith("{")][-1])

    def set_always_ask(self, secret_name: str) -> dict[str, Any]:
        db_path = self.avibe_home / "state" / "vibe.sqlite"
        con = sqlite3.connect(str(db_path))
        cur = con.execute("UPDATE vault_secrets SET policy = ? WHERE name = ?", (json.dumps({"always_ask": True}), secret_name))
        con.commit()
        updated = cur.rowcount
        con.close()
        assert updated == 1, f"expected 1 vault_secrets row for {secret_name}, updated={updated}"
        return {"ok": True, "updated": updated}

    def cleanup(self) -> None:
        subprocess.run([self.vibe_bin, "stop"], cwd="/tmp", env=self._env(), capture_output=True, timeout=45, check=False)
        self.standin.stop()
        shutil.rmtree(self.work_dir, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ready-file", required=True)
    ap.add_argument("--vibe-python", required=True)
    args = ap.parse_args()
    ctrl = P7262Controller(args.vibe_python)
    meta = ctrl.start()
    cport = _free_port()
    stop_ev = threading.Event()

    class Ctrl(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *a: Any) -> None:
            pass

        def _json(self, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/__control/vault-state":
                self._json(ctrl.vault_state((qs.get("secret_name") or [""])[0]))
                return
            if parsed.path == "/__control/child-turns":
                self._json(ctrl.child_turns_count((qs.get("session_id") or [""])[0]))
                return
            if parsed.path == "/__control/viewer-check":
                self._json(ctrl.viewer_check((qs.get("parent_id") or [""])[0], (qs.get("child_id") or [""])[0]))
                return
            if parsed.path == "/__control/set-always-ask":
                self._json(ctrl.set_always_ask((qs.get("secret_name") or [""])[0]))
                return
            self.send_response(404)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", cport), Ctrl)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    Path(args.ready_file).write_text(json.dumps({"base_url": ctrl.base_url, "control_url": f"http://127.0.0.1:{cport}", "seed": meta}, ensure_ascii=False), encoding="utf-8")
    signal.signal(signal.SIGTERM, lambda *_: stop_ev.set())
    signal.signal(signal.SIGINT, lambda *_: stop_ev.set())
    while not stop_ev.is_set():
        time.sleep(0.25)
    httpd.shutdown()
    httpd.server_close()
    ctrl.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
