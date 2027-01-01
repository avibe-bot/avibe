#!/usr/bin/env python3
"""3.3.1rc1 UI Lead Part 2 Harness (a–f: #7391, #7300, #7294, #7264, #7292, #7392).

Runs purely on loopback (127.0.0.1) against the verified wheel's installed site-packages (from /tmp):
- Loopback Anthropic stand-in supporting controllable delay (`set-delay`, e.g. 120s + instant release on 0),
  controllable failure (`set-fail`), and RFC 6455 `avibe-asr-v1` WebSocket transcription (`set-asr-text`)
  for real hold-to-talk voice takes (#7294).
- Pre-seeds one ordinary Vibey chat (with 1 answered message for #7391 positive control), one active waiting
  scheduled task (so Waits page renders 等待中 / 暂停 / 已结束 tabs for #7264 empty-group sentences),
  and configures loopback Anthropic + loopback ASR consent.
- Provides `GET /__control/db-messages` counting exact `author = 'user'` rows in `vibe.sqlite` (#7294).
- Provides `POST /__control/start-setup-e` / `stop-setup-e` to spin up a fresh un-configured home for #7292
  Setup card flight verification in light and dark themes.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.cookiejar as _cj
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import urllib.request

_STANDIN_KEY = "sk-ant-part2-loopback-001"
_MODEL_ID = "claude-sonnet-4-5"
_TAG_RE = re.compile(r"\b(P2_[A-Z0-9_]+)\b")
_TOPIC_HDR_RE = re.compile(r"\[Topic\s+((?:ses[a-z0-9_]+|top[a-z0-9_]+|main)(?:/\d{1,6})?)\b")
_TOPIC_ADDR_RE = re.compile(r"(?m)(?<![/\w-])((?:ses[a-z0-9_]+|top[a-z0-9_]+|main)/\d{1,6})(?=[\s\]\),.:;]|$)")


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


def _extract_last_tool_result_text(body: dict[str, Any]) -> str | None:
    msgs = body.get("messages") or []
    if not msgs or not isinstance(msgs[-1], dict):
        return None
    c = msgs[-1].get("content")
    if isinstance(c, list):
        for blk in reversed(c):
            if isinstance(blk, dict) and blk.get("type") == "tool_result":
                tc = blk.get("content")
                if isinstance(tc, str):
                    return tc
                if isinstance(tc, list):
                    return "\n".join(str(x.get("text", "")) for x in tc if isinstance(x, dict))
                return ""
    return None


class Part2Standin:
    """Loopback Anthropic + RFC 6455 avibe-asr-v1 stand-in."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self.delay_ms = 0
        self.fail_next = 0
        self.asr_text = "P2_VOICE_503_SPOKEN 语音消息重发测试"
        self.requests: list[dict[str, Any]] = []
        self._port = _free_port()
        self.base_url = f"http://127.0.0.1:{self._port}"
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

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
                try:
                    for name, pl in events:
                        self.wfile.write(f"event: {name}\ndata: {json.dumps(pl, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                except Exception:
                    pass

            def _emit_text(self, msg_id: str, model: str, text: str, stream: bool) -> None:
                if stream:
                    self._send_sse([
                        ("message_start", {"type": "message_start", "message": {"id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [], "stop_reason": None, "usage": {"input_tokens": 12, "output_tokens": 1}}}),
                        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
                        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 16}}),
                        ("message_stop", {"type": "message_stop"}),
                    ])
                else:
                    self._send_json(200, {"id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": {"input_tokens": 12, "output_tokens": 16}})

            def _emit_bash(self, msg_id: str, model: str, tool_id: str, cmd: str, stream: bool) -> None:
                if stream:
                    self._send_sse([
                        ("message_start", {"type": "message_start", "message": {"id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [], "stop_reason": None, "usage": {"input_tokens": 14, "output_tokens": 1}}}),
                        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": tool_id, "name": "bash", "input": {}}}),
                        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps({"command": cmd}, ensure_ascii=False)}}),
                        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 22}}),
                        ("message_stop", {"type": "message_stop"}),
                    ])
                else:
                    self._send_json(200, {"id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [{"type": "tool_use", "id": tool_id, "name": "bash", "input": {"command": cmd}}], "stop_reason": "tool_use", "usage": {"input_tokens": 14, "output_tokens": 22}})

            def _ws_read_exact(self, n: int) -> bytes | None:
                buf = bytearray()
                while len(buf) < n:
                    chunk = self.rfile.read(n - len(buf))
                    if not chunk:
                        return None
                    buf.extend(chunk)
                return bytes(buf)

            def _ws_read_frame(self) -> tuple[int, bytes] | None:
                hdr = self._ws_read_exact(2)
                if not hdr:
                    return None
                opcode = hdr[0] & 0x0F
                masked = bool(hdr[1] & 0x80)
                length = hdr[1] & 0x7F
                if length == 126:
                    ext = self._ws_read_exact(2)
                    if not ext:
                        return None
                    length = struct.unpack("!H", ext)[0]
                elif length == 127:
                    ext = self._ws_read_exact(8)
                    if not ext:
                        return None
                    length = struct.unpack("!Q", ext)[0]
                mask = self._ws_read_exact(4) if masked else b""
                payload = self._ws_read_exact(length) if length else b""
                if payload is None:
                    return None
                if masked and mask:
                    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
                return opcode, payload

            def _ws_send_text(self, obj: dict[str, Any]) -> None:
                data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                n = len(data)
                if n < 126:
                    hdr = bytes([0x81, n])
                elif n < 65536:
                    hdr = bytes([0x81, 126]) + struct.pack("!H", n)
                else:
                    hdr = bytes([0x81, 127]) + struct.pack("!Q", n)
                self.wfile.write(hdr + data)
                self.wfile.flush()

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if (self.headers.get("Upgrade") or "").lower() == "websocket":
                    ws_key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
                    accept = base64.b64encode(hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
                    proto_hdr = (self.headers.get("Sec-WebSocket-Protocol") or "").strip()
                    proto_line = f"Sec-WebSocket-Protocol: {proto_hdr.split(',')[0].strip()}\r\n" if proto_hdr else ""
                    resp = (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n"
                        f"{proto_line}\r\n"
                    ).encode("ascii")
                    try:
                        self.connection.settimeout(25.0)
                        self.wfile.write(resp)
                        self.wfile.flush()
                        self._ws_send_text({"type": "ready", "protocol": "avibe-asr-v1"})
                        sent_preview = False
                        while True:
                            frame = self._ws_read_frame()
                            if frame is None:
                                break
                            opcode, payload = frame
                            if opcode == 0x8:
                                self.wfile.write(b"\x88\x02\x03\xe8")
                                self.wfile.flush()
                                break
                            if opcode == 0x9:
                                self.wfile.write(bytes([0x8A, len(payload)]) + payload)
                                self.wfile.flush()
                                continue
                            if opcode == 0x2:
                                if not sent_preview:
                                    sent_preview = True
                                    self._ws_send_text({"type": "preview", "text": standin.asr_text, "stash": ""})
                            elif opcode == 0x1:
                                try:
                                    msg = json.loads(payload.decode("utf-8", errors="replace"))
                                except Exception:
                                    continue
                                mtype = msg.get("type") if isinstance(msg, dict) else None
                                if mtype == "audio" and not sent_preview:
                                    sent_preview = True
                                    self._ws_send_text({"type": "preview", "text": standin.asr_text, "stash": ""})
                                elif mtype in ("finish", "end", "stop", "commit"):
                                    self._ws_send_text({"type": "final", "text": standin.asr_text, "cleanup": "success"})
                                    self._ws_send_text({"type": "finished"})
                                    self.wfile.write(b"\x88\x02\x03\xe8")
                                    self.wfile.flush()
                                    break
                    except Exception:
                        pass
                    self.close_connection = True
                    return

                if path == "/models-dev.json":
                    self._send_json(200, {
                        "anthropic": {"models": {_MODEL_ID: {"id": _MODEL_ID, "name": "Claude Sonnet 4.5", "limit": {"context": 200000, "output": 8192}, "modalities": {"input": ["text", "image"], "output": ["text"]}}}},
                    })
                    return
                if path.endswith("/models"):
                    if not standin._valid_key(self.headers):
                        self._send_json(401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid key"}})
                        return
                    self._send_json(200, {"data": [{"id": _MODEL_ID, "type": "model", "display_name": "Claude Sonnet 4.5"}], "has_more": False})
                    return
                if path.endswith("/asr/status") or path.endswith("/voice/asr"):
                    self._send_json(200, {"ok": True, "enabled": True, "ws_url": f"ws://127.0.0.1:{standin._port}/asr/ws"})
                    return
                self._send_json(404, {"type": "error", "error": {"type": "not_found_error", "message": "not found"}})

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length else b"{}"

                if path.endswith("/device-token") or path.endswith("/user-token") or path.endswith("/asr-token"):
                    self._send_json(200, {
                        "access_token": "p2-loopback-asr-token",
                        "token": "p2-loopback-asr-token",
                        "ws_url": f"ws://127.0.0.1:{standin._port}/api/cloud/voice/realtime",
                        "url": f"ws://127.0.0.1:{standin._port}/api/cloud/voice/realtime",
                        "expires_in": 300,
                        "capabilities": [],
                    })
                    return

                if path in ("/api/cloud/voice/dictations", "/v1/voice/dictations", "/v1/audio/transcriptions"):
                    if b'name="final"\r\n\r\nfalse' in raw:
                        self._send_json(200, {"receipt": "p2-rcpt-0", "sequence": 0})
                    else:
                        self._send_json(200, {
                            "text": standin.asr_text,
                            "transcript": standin.asr_text,
                            "status": "completed",
                        })
                    return

                if path.endswith("/count_tokens"):
                    self._send_json(200, {"input_tokens": 16})
                    return

                if not path.endswith("/messages"):
                    self._send_json(404, {"type": "error", "error": {"type": "not_found_error", "message": f"unsupported {path}"}})
                    return
                if not standin._valid_key(self.headers):
                    self._send_json(401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid key"}})
                    return

                req_body = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
                msgs = req_body.get("messages")
                if not msgs or int(req_body.get("max_tokens", 1) or 0) <= 0 or not req_body.get("model"):
                    self._send_json(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "model required"}})
                    return

                with standin._lock:
                    standin._seq += 1
                    seq = standin._seq
                    delay_ms = standin.delay_ms
                    should_fail = standin.fail_next > 0
                    if should_fail:
                        standin.fail_next -= 1

                tool_res = _extract_last_tool_result_text(req_body)
                user_texts = _extract_user_texts(req_body)
                last_user = user_texts[-1] if user_texts else ""
                req_model = str(req_body.get("model") or _MODEL_ID)
                stream = bool(req_body.get("stream", False))
                tools = req_body.get("tools") or []
                has_bash = any(isinstance(t, dict) and t.get("name") == "bash" for t in tools)
                sys_raw = req_body.get("system") or ""
                sys_text = sys_raw if isinstance(sys_raw, str) else json.dumps(sys_raw, ensure_ascii=False)
                speaks_by_send = has_bash and ("vibe send" in sys_text)

                with standin._lock:
                    standin.requests.append({"seq": seq, "ts": time.time(), "is_tool_result": tool_res is not None, "failed": should_fail, "delay_ms": delay_ms, "last_user_snip": last_user[-220:]})

                if should_fail and tool_res is None:
                    self._send_json(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "intentional_part2_turn_failure_7392"}})
                    return

                if tool_res is not None:
                    self._emit_text(f"msg_p2_{seq}", req_model, "{}", stream)
                    return

                if delay_ms > 0:
                    deadline = time.monotonic() + (delay_ms / 1000.0)
                    while time.monotonic() < deadline and standin.delay_ms > 0:
                        time.sleep(0.05)

                tags = list(dict.fromkeys(_TAG_RE.findall(last_user)))
                # Do NOT echo P2_VOICE_503_* tokens in bash tool commands/replies so activity indicators never pollute #7294 DOM occurrence counts!
                non_voice_tags = [t for t in tags if not t.startswith("P2_VOICE_503_")]
                tag_str = "+".join(non_voice_tags[:4]) if non_voice_tags else f"turn-{seq}"
                if speaks_by_send:
                    addr: str | None = None
                    for txt in reversed(user_texts):
                        hm = _TOPIC_HDR_RE.search(txt)
                        if hm:
                            addr = hm.group(1)
                            break
                    if addr is None:
                        for txt in reversed(user_texts):
                            m = _TOPIC_ADDR_RE.search(txt)
                            if m:
                                addr = m.group(1)
                                break
                    if addr:
                        reply = f"P2_PARTNER_REPLY::{tag_str}::seq-{seq}"
                        cmd = f"printf '%s' {json.dumps(reply, ensure_ascii=False)} | vibe send {addr}"
                        self._emit_bash(f"msg_p2_{seq}", req_model, f"toolu_p2_{seq}", cmd, stream)
                        return

                self._emit_text(f"msg_p2_{seq}", req_model, f"P2_REPLY::seq-{seq}::ack", stream)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", self._port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


class Part2Controller:
    def __init__(self, *, vibe_python: str) -> None:
        self.vibe_python = vibe_python
        self.vibe_bin = str(Path(vibe_python).parent / "vibe")
        self.vibe_dir = str(Path(vibe_python).parent)
        self.work_dir = Path(tempfile.mkdtemp(prefix="avibe-p2-"))
        self.avibe_home = self.work_dir / "avibe_home"
        self.avibe_home.mkdir(parents=True, exist_ok=True)
        self.port = 5123
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.standin = Part2Standin()
        self.setup_e_dir: Path | None = None
        self.setup_e_port: int | None = None
        self.seed_meta: dict[str, Any] = {}

    def _env(self, home: Path, extra_port: int | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.vibe_dir}:{env.get('PATH', '')}"
        env["AVIBE_HOME"] = str(home)
        env["VIBE_HOME"] = str(home)
        env["HOME"] = str(home.parent)
        env["VIBE_UI_OPEN_BROWSER"] = "0"
        env["AVIBE_MODELS_DEV_URL"] = f"{self.standin.base_url}/models-dev.json"
        env["VIBE_INSTALL_SKIP_ASKILL"] = "1"
        env["VIBE_ASKILL_AUTO_UPDATE"] = "0"
        env["VIBE_INSTALL_SKIP_SHOW_RUNTIME"] = "1"
        if extra_port is not None:
            env["VIBE_UI_PORT"] = str(extra_port)
        env.pop("PYTHONPATH", None)
        return env

    def _wait_api(self, url: str, timeout: float = 60.0) -> str:
        deadline = time.monotonic() + timeout
        last_err = ""
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{url}/api/version", timeout=3.0) as r:
                    if r.status == 200:
                        return str(json.loads(r.read().decode()).get("current") or "")
            except Exception as e:
                last_err = str(e)
            time.sleep(0.3)
        raise RuntimeError(f"UI at {url} not ready: {last_err}")

    def _api_client(self, base_url: str):
        cj = _cj.CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        with op.open(f"{base_url}/api/models/sources", timeout=20) as r:
            _ = r.read()
        csrf = next((c.value for c in cj if c.name == "vibe_csrf_token"), "")

        def req(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            r = urllib.request.Request(
                f"{base_url}{path}", data=data, method=method,
                headers={"Content-Type": "application/json", "Origin": base_url, "X-Vibe-CSRF-Token": csrf},
            )
            with op.open(r, timeout=60) as resp:
                return resp.status, json.loads(resp.read().decode())

        return req

    def start_and_seed(self) -> dict[str, Any]:
        self.standin.start()
        env = self._env(self.avibe_home)
        # Pre-write config.json BEFORE vibe start so UI server loads setup_completed=True & audio_asr.enabled=True into memory!
        (self.avibe_home / "config").mkdir(parents=True, exist_ok=True)
        pre_cfg_code = f"""
import json, os, sys
from pathlib import Path
os.chdir('/tmp')
sys.path = [p for p in sys.path if p not in ('', '.', '/home/runner/work/avibe/avibe')]
from config.v2_config import V2Config
cfg = V2Config.default()
cfg.language = "zh"
cfg.ui.setup_port = {self.port}
cfg.setup_completed = True
cfg.save()
cfg_path = Path(os.environ['AVIBE_HOME']) / 'config' / 'config.json'
raw = json.loads(cfg_path.read_text(encoding='utf-8'))
raw['language'] = 'zh'
raw['setup_completed'] = True
raw.setdefault('audio_asr', {{}})['enabled'] = True
raw.setdefault('audio_asr', {{}})['enabled_configured'] = True
vc = raw.setdefault('remote_access', {{}}).setdefault('vibe_cloud', {{}})
vc.update({{'enabled': True, 'backend_url': {json.dumps(self.standin.base_url)}, 'instance_id': 'inst_p2_loopback', 'instance_secret': 'p2-loopback-secret'}})
cfg_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding='utf-8')
"""
        subprocess.run([self.vibe_python, "-c", pre_cfg_code], cwd="/tmp", env=env, check=True, timeout=30)

        p = subprocess.run([self.vibe_bin, "start"], cwd="/tmp", env=env, capture_output=True, text=True, timeout=90)
        if p.returncode != 0:
            raise RuntimeError(f"vibe start failed ({p.returncode}): {p.stdout} {p.stderr}")
        version = self._wait_api(self.base_url)

        api = self._api_client(self.base_url)
        _, cfg_live = api("GET", "/api/config")
        assert not (cfg_live.get("setup_state") or {}).get("needs_setup", True), f"Expected needs_setup=False, got {cfg_live.get('setup_state')}"
        st, created = api("POST", "/api/models/sources", {
            "kind": "api_key", "vendor": "custom", "display_name": "p2-loopback",
            "base_url": self.standin.base_url, "key": _STANDIN_KEY,
            "protocol": "anthropic", "supply_channel": "hub", "billing": "metered",
        })
        assert st in (200, 201) and created.get("source"), f"create_source failed: {st} {created}"
        src_id = created["source"]["id"]

        # Register _MODEL_ID on Vibey's catalog & routing chain (same proven path as s2_walk_harness.py!)
        _, v_res = api("GET", "/api/models/agents/vibey/models")
        vibey_models = (v_res.get("agent") or {}).get("catalog_models") or []
        existing_ids = {m["id"] for m in vibey_models if isinstance(m, dict) and "id" in m}
        if _MODEL_ID not in existing_ids:
            st_m, res_m = api("PUT", "/api/models/agents/vibey/models", {
                "baseline": vibey_models,
                "models": [*vibey_models, {"id": _MODEL_ID, "origin": "manual"}],
            })
            assert st_m in (200, 201), f"PUT /api/models/agents/vibey/models failed: {st_m} {res_m}"
        st_c, res_c = api("PUT", f"/api/models/agents/vibey/chain?model={_MODEL_ID}", {
            "hops": [{"source_id": src_id, "model_id": _MODEL_ID}],
        })
        assert st_c in (200, 201), f"PUT vibey chain failed: {st_c} {res_c}"

        try:
            api("PUT", "/api/asr/consent", {"choice": "granted"})
        except Exception:
            pass

        seed_code = """
import importlib.metadata, json, os, sys, vibe
os.chdir('/tmp')
sys.path = [p for p in sys.path if p not in ('', '.', '/home/runner/work/avibe/avibe')]
from core.bots import BotService
from storage.db import get_cached_sqlite_engine
from storage import projects_service, workbench_sessions_service as sessions, messages_service as svc

eng = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()

with eng.begin() as conn:
    projs = projects_service.list_projects(conn)
    proj = projs[0] if projs else None
    ord_scope = proj["scope_id"] if proj else None
    ord_chat = sessions.create_session(
        conn, scope_id=ord_scope, agent_backend="vibey", agent_name="vibey",
        title="Part2 Ordinary Chat", visibility="foreground",
    )
    ord_id = ord_chat["id"]
    svc.append(conn, scope_id=ord_scope, session_id=ord_id, platform="avibe", author="user", message_type="user", text="P2_SEED_QUESTION 普通对话初始问题")
    m_ans = svc.append(conn, scope_id=ord_scope, session_id=ord_id, platform="avibe", author="agent", message_type="result", text="P2_SEED_ANSWER 这是用来验证正对照消息栏的已有回答")
    svc.mark_session_read(conn, ord_id)
    # Assign loopback model directly to Vibey agents & sessions so main partner & ordinary chat speak live immediately!
    conn.exec_driver_sql("UPDATE agents SET model=? WHERE backend='vibey'", ("claude-sonnet-4-5",))
    conn.exec_driver_sql("UPDATE agent_sessions SET model=? WHERE agent_backend='vibey'", ("claude-sonnet-4-5",))

    print(json.dumps({
        "ordinary_chat_id": ord_id,
        "ordinary_answered_msg_id": m_ans["id"],
        "version": importlib.metadata.version("avibe-os"),
        "vibe_file": getattr(vibe, "__file__", ""),
    }, ensure_ascii=False))
"""
        sp = subprocess.run([self.vibe_python, "-c", seed_code], cwd="/tmp", env=env, capture_output=True, text=True, timeout=60)
        if sp.returncode != 0:
            raise RuntimeError(f"part2 seed failed: {sp.stderr}")
        meta = json.loads([ln for ln in sp.stdout.splitlines() if ln.strip().startswith("{")][-1])

        # Seed 1 active waiting scheduled task so Waits page renders 等待中 / 暂停 / 已结束 tabs (#7264)
        tp = subprocess.run(
            [self.vibe_bin, "task", "add", "--name", "Part2 Active Waiting Task", "--cron", "0 3 1 7 *", "--session-id", "ses_main", "--message", "Wait task for #7264"],
            cwd="/tmp", env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert tp.returncode == 0, f"vibe task add failed ({tp.returncode}): {tp.stdout} {tp.stderr}"
        # Check ASR status for diagnostics (#7294)
        try:
            _, asr_st = api("GET", "/api/asr/status")
        except Exception as e:
            asr_st = {"error": str(e)}
        # Wait for Model Hub engine to become ready
        deadline = time.monotonic() + 180.0
        while time.monotonic() < deadline:
            try:
                _, st_eng = api("GET", "/api/models/runtime")
                if (st_eng.get("runtime") or st_eng).get("running") or (st_eng.get("runtime") or st_eng).get("status") == "ready":
                    break
            except Exception:
                pass
            time.sleep(1.5)

        self.seed_meta = {**meta, "version": version, "asr_status": asr_st}
        return self.seed_meta

    def seed_reserved_waiting(self, session_id: str, text: str) -> dict[str, Any]:
        """Insert a genuine state='reserved' user delivery via Avibe's own message_deliveries.insert_delivery (#7391)."""
        code = f"""
import json, os, sys
os.chdir('/tmp')
sys.path = [p for p in sys.path if p not in ('', '.', '/home/runner/work/avibe/avibe')]
from storage.db import get_cached_sqlite_engine
from storage import message_deliveries as store
eng = get_cached_sqlite_engine()
with eng.begin() as conn:
    did = store.new_delivery_id()
    snap = store.message_snapshot(scope_id=None, session_id={session_id!r}, platform='avibe', author='user', source='user', text={text!r})
    store.insert_delivery(
        conn,
        now=store.turn_now_iso(),  # As the web composer sends it: a whole second sorts before what came earlier in it.
        delivery_id=did,
        session_id={session_id!r},
        priority='p1',
        state='reserved',
        dispatch_text={text!r},
        snapshot=snap,
        history_event={{'kind': 'admission', 'policy': {{'id': 'default', 'reason': 'source:web_composer'}}}},
    )
    print(json.dumps({{'delivery_id': did}}))
"""
        sp = subprocess.run([self.vibe_python, "-c", code], cwd="/tmp", env=self._env(self.avibe_home), capture_output=True, text=True, timeout=30)
        if sp.returncode != 0:
            raise RuntimeError(f"seed_reserved_waiting failed: {sp.stderr}")
        return json.loads([ln for ln in sp.stdout.splitlines() if ln.strip().startswith("{")][-1])

    def db_messages_count(self, session_id: str, needle: str) -> dict[str, Any]:
        """Count ONLY author='user' rows containing needle (plus all_count for diagnostics, UI lead c2)."""
        db_path = self.avibe_home / "state" / "vibe.sqlite"
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT id, type, author, content_text FROM messages WHERE session_id = ? ORDER BY rowid ASC",
            (session_id,),
        ).fetchall()
        con.close()
        user_matched = [{"id": r[0], "type": r[1], "author": r[2]} for r in rows if r[2] == "user" and needle in (r[3] or "")]
        all_matched = [{"id": r[0], "type": r[1], "author": r[2]} for r in rows if needle in (r[3] or "")]
        return {
            "session_id": session_id,
            "needle": needle,
            "count": len(user_matched),
            "all_count": len(all_matched),
            "rows": user_matched,
        }

    def start_setup_e(self) -> dict[str, Any]:
        self.stop_setup_e()
        port = _free_port()
        sdir = self.work_dir / f"setup_e_{port}"
        shome = sdir / "avibe_home"
        shome.mkdir(parents=True, exist_ok=True)
        (shome / "config").mkdir(parents=True, exist_ok=True)
        env = self._env(shome, extra_port=port)
        seed_port = f"""
import os, sys
os.chdir('/tmp')
sys.path = [p for p in sys.path if p not in ('', '.', '/home/runner/work/avibe/avibe')]
from config.v2_config import V2Config
cfg = V2Config.default()
cfg.language = "zh"
cfg.ui.setup_port = {port}
cfg.setup_completed = False
cfg.save()
"""
        subprocess.run([self.vibe_python, "-c", seed_port], cwd="/tmp", env=env, check=True, timeout=30)
        p = subprocess.run([self.vibe_bin, "start"], cwd="/tmp", env=env, capture_output=True, text=True, timeout=90)
        if p.returncode != 0:
            raise RuntimeError(f"setup_e start failed: {p.stdout} {p.stderr}")
        url = f"http://127.0.0.1:{port}"
        ver = self._wait_api(url, timeout=60.0)
        # Register loopback Anthropic source (while keeping setup_completed=False!) so Step 2 (providers) -> Step 3 (assistants) Continue button is enabled!
        s_api = self._api_client(url)
        st, created = s_api("POST", "/api/models/sources", {
            "kind": "api_key", "vendor": "custom", "display_name": "p2-setup-e-loopback",
            "base_url": self.standin.base_url, "key": _STANDIN_KEY,
            "protocol": "anthropic", "supply_channel": "hub", "billing": "metered",
        })
        assert st in (200, 201) and created.get("source"), f"setup_e create_source failed: {st} {created}"
        self.setup_e_dir = sdir
        self.setup_e_port = port
        return {"url": url, "version": ver}

    def stop_setup_e(self) -> None:
        if self.setup_e_dir is not None:
            shome = self.setup_e_dir / "avibe_home"
            subprocess.run([self.vibe_bin, "stop"], cwd="/tmp", env=self._env(shome), capture_output=True, timeout=30, check=False)
            shutil.rmtree(self.setup_e_dir, ignore_errors=True)
            self.setup_e_dir = None
            self.setup_e_port = None

    def cleanup(self) -> None:
        self.stop_setup_e()
        subprocess.run([self.vibe_bin, "stop"], cwd="/tmp", env=self._env(self.avibe_home), capture_output=True, timeout=45, check=False)
        self.standin.stop()
        shutil.rmtree(self.work_dir, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ready-file", required=True)
    ap.add_argument("--vibe-python", required=True)
    args = ap.parse_args()

    ctrl = Part2Controller(vibe_python=args.vibe_python)
    meta = ctrl.start_and_seed()
    ctrl_port = _free_port()
    stop_ev = threading.Event()

    class CtrlHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *a: Any) -> None:
            pass

        def _send(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/__control/db-messages":
                qs = parse_qs(parsed.query)
                sid = (qs.get("session_id") or [""])[0]
                needle = (qs.get("needle") or [""])[0]
                self._send(200, {"ok": True, **ctrl.db_messages_count(sid, needle)})
                return
            if parsed.path == "/__control/info":
                self._send(200, {"ok": True, "requests": list(ctrl.standin.requests[-30:])})
                return
            self._send(404, {"ok": False})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            n = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
            if parsed.path == "/__control/set-delay":
                ctrl.standin.delay_ms = int(body.get("delay_ms", 0))
                self._send(200, {"ok": True, "delay_ms": ctrl.standin.delay_ms})
                return
            if parsed.path == "/__control/set-fail":
                ctrl.standin.fail_next = int(body.get("fail_next", 0))
                self._send(200, {"ok": True, "fail_next": ctrl.standin.fail_next})
                return
            if parsed.path == "/__control/set-asr-text":
                ctrl.standin.asr_text = str(body.get("text") or "")
                self._send(200, {"ok": True, "asr_text": ctrl.standin.asr_text})
                return
            if parsed.path == "/__control/seed-reserved-waiting":
                res = ctrl.seed_reserved_waiting(str(body.get("session_id") or "ses_main"), str(body.get("text") or ""))
                self._send(200, {"ok": True, **res})
                return
            if parsed.path == "/__control/start-setup-e":
                self._send(200, {"ok": True, **ctrl.start_setup_e()})
                return
            if parsed.path == "/__control/stop-setup-e":
                ctrl.stop_setup_e()
                self._send(200, {"ok": True})
                return
            self._send(404, {"ok": False})

    httpd = ThreadingHTTPServer(("127.0.0.1", ctrl_port), CtrlHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    Path(args.ready_file).write_text(json.dumps({
        "base_url": ctrl.base_url,
        "control_url": f"http://127.0.0.1:{ctrl_port}",
        "standin_url": ctrl.standin.base_url,
        "standin_key": _STANDIN_KEY,
        "seed": meta,
    }, ensure_ascii=False), encoding="utf-8")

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
