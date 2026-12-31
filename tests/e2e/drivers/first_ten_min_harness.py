#!/usr/bin/env python3
"""First-Ten-Minutes Harness for 3.3.0 (1b6f1477) on a completely empty fresh home.

Supports:
- Standard fresh-home `vibe start` from a clean venv OR an `install.sh`-installed `vibe` launcher (`--vibe-bin`, `--existing-avibe-home`, `--home-dir`).
- Zero files written into AVIBE_HOME before `vibe start` (no config.json, no vibe.sqlite, no pre-staged Model Hub engine).
- Optional `--hold-engine`: pre-downloads the REAL pinned CLIProxyAPI engine archive into a temp dir, serves it
  from a local HTTPS loopback proxy (`https://127.0.0.1:<port>/...` with a temp CA via `SSL_CERT_FILE`) via
  `VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH`, and HOLDS the engine download response open until Playwright calls
  `POST /__control/release-engine` AFTER saving the API key (#7239 genuine pre-engine API-key proof!).
- Loopback Anthropic stand-in with real credential validation & authoritative `[Topic <addr>]` extraction.
"""
from __future__ import annotations

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlparse
import urllib.request

_STANDIN_KEY = "sk-ant-ftm-standin-valid-key-001"
_MODEL_ID = "claude-sonnet-4-5"
_TAG_RE = re.compile(r"\b(FTM_[A-Z0-9_]+)\b")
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
        content = m.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            parts = [
                blk["text"]
                for blk in content
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str)
            ]
            if parts:
                texts.append("\n".join(parts))
    return texts


def _extract_last_tool_result_text(body: dict[str, Any]) -> str | None:
    msgs = body.get("messages") or []
    if not msgs or not isinstance(msgs[-1], dict):
        return None
    content = msgs[-1].get("content")
    if isinstance(content, list):
        for blk in reversed(content):
            if isinstance(blk, dict) and blk.get("type") == "tool_result":
                tc = blk.get("content")
                if isinstance(tc, str):
                    return tc
                if isinstance(tc, list):
                    return "\n".join(str(x.get("text", "")) for x in tc if isinstance(x, dict))
                return ""
    return None


class EngineHoldProxy:
    """Loopback HTTPS server holding the REAL Model Hub engine archive until released (proves #7239)."""

    def __init__(self, work_dir: Path, archive_path: Path, manifest_data: dict[str, Any], platform_key: str) -> None:
        self.work_dir = work_dir
        self.archive_path = archive_path
        self.archive_bytes = archive_path.read_bytes()
        self.port = _free_port()
        self.released = threading.Event()
        self.request_seen = threading.Event()
        self.requests_count = 0
        self.ca_bundle_path = work_dir / "engine_proxy_ca_bundle.pem"
        self.cert_path = work_dir / "engine_proxy_cert.pem"
        self.key_path = work_dir / "engine_proxy_key.pem"
        self.manifest_path = work_dir / "cliproxyapi_hold_manifest.json"
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

        # Generate self-signed cert for 127.0.0.1 and build combined CA bundle (system CAs + our cert)
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(self.key_path), "-out", str(self.cert_path),
            "-days", "1", "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        sys_ca_parts: list[bytes] = []
        for cand in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem"):
            if Path(cand).is_file():
                sys_ca_parts.append(Path(cand).read_bytes())
                break
        try:
            import certifi
            sys_ca_parts.append(Path(certifi.where()).read_bytes())
        except Exception:
            pass
        sys_ca_parts.append(self.cert_path.read_bytes())
        self.ca_bundle_path.write_bytes(b"\n".join(sys_ca_parts) + b"\n")

        # Rewrite ONLY the target platform's archive URL to https://127.0.0.1:<port>/engine.tar.gz (exact sha256/size preserved!)
        m = json.loads(json.dumps(manifest_data))
        assets = m.get("assets") or m.get("platforms") or []
        if isinstance(assets, list):
            matched = [a for a in assets if isinstance(a, dict) and a.get("platform") == platform_key]
            if not matched:
                raise RuntimeError(f"Platform {platform_key} not in engine manifest list: {[a.get('platform') for a in assets if isinstance(a, dict)]}")
            matched[0]["url"] = f"https://127.0.0.1:{self.port}/engine.tar.gz"
        elif isinstance(assets, dict) and platform_key in assets:
            assets[platform_key]["url"] = f"https://127.0.0.1:{self.port}/engine.tar.gz"
        else:
            raise RuntimeError(f"Platform {platform_key} not in engine manifest")
        self.manifest_path.write_text(json.dumps(m, indent=2), encoding="utf-8")

    def start(self) -> None:
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *a: Any) -> None:
                pass

            def do_HEAD(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Length", str(len(proxy.archive_bytes)))
                self.end_headers()

            def do_GET(self) -> None:
                proxy.requests_count += 1
                proxy.request_seen.set()
                total = len(proxy.archive_bytes)
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Length", str(total))
                self.end_headers()
                # Trickle first 64 KiB immediately so progress UI enters active downloading state,
                # then HOLD until Playwright calls /__control/release-engine (capped at 120s safety)!
                head = min(65536, total)
                try:
                    self.wfile.write(proxy.archive_bytes[:head])
                    self.wfile.flush()
                    off = head
                    # Trickle 16 KiB every 4s while held so urllib's 60s socket read timeout never trips!
                    hold_deadline = time.monotonic() + 120.0
                    while not proxy.released.is_set() and time.monotonic() < hold_deadline and off < total - 262144:
                        if proxy.released.wait(timeout=4.0):
                            break
                        nxt = min(off + 16384, total - 262144)
                        self.wfile.write(proxy.archive_bytes[off:nxt])
                        self.wfile.flush()
                        off = nxt
                    view = memoryview(proxy.archive_bytes)[off:]
                    step = 262144
                    for idx in range(0, len(view), step):
                        self.wfile.write(view[idx : idx + step])
                        self.wfile.flush()
                except Exception:
                    pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(self.cert_path), keyfile=str(self.key_path))
        self._httpd.socket = ctx.wrap_socket(self._httpd.socket, server_side=True)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def release(self) -> None:
        self.released.set()

    def stop(self) -> None:
        self.released.set()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


class FirstTenMinStandin:
    """Loopback Anthropic API stand-in that passes Model Hub's real Auto-detect & key auth probes."""

    def __init__(self, *, poison_reply: bool = False) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self.poison_reply = poison_reply
        self.requests: list[dict[str, Any]] = []
        self._port = _free_port()
        self.base_url = f"http://127.0.0.1:{self._port}"
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _valid_key(self, headers: Any) -> bool:
        x_key = (headers.get("x-api-key") or "").strip()
        if x_key == _STANDIN_KEY:
            return True
        auth = (headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer ") and auth[7:].strip() == _STANDIN_KEY:
            return True
        return False

    def start(self) -> None:
        standin = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *a: Any) -> None:
                pass

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_sse(self, events: list[tuple[str, dict[str, Any]]]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                try:
                    for ev_name, payload in events:
                        chunk = f"event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(chunk)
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
                        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 18}}),
                        ("message_stop", {"type": "message_stop"}),
                    ])
                else:
                    self._send_json(200, {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": [{"type": "text", "text": text}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 12, "output_tokens": 18},
                    })

            def _emit_tool_use(self, msg_id: str, model: str, tool_id: str, cmd: str, stream: bool) -> None:
                if stream:
                    inp_json = json.dumps({"command": cmd}, ensure_ascii=False)
                    self._send_sse([
                        ("message_start", {"type": "message_start", "message": {"id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [], "stop_reason": None, "usage": {"input_tokens": 16, "output_tokens": 1}}}),
                        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": tool_id, "name": "bash", "input": {}}}),
                        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": inp_json}}),
                        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 24}}),
                        ("message_stop", {"type": "message_stop"}),
                    ])
                else:
                    self._send_json(200, {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": [{"type": "tool_use", "id": tool_id, "name": "bash", "input": {"command": cmd}}],
                        "stop_reason": "tool_use",
                        "usage": {"input_tokens": 16, "output_tokens": 24},
                    })

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if path == "/models-dev.json":
                    self._send_json(200, {
                        "anthropic": {
                            "models": {
                                _MODEL_ID: {
                                    "id": _MODEL_ID,
                                    "name": "Claude Sonnet 4.5",
                                    "limit": {"context": 200000, "output": 8192},
                                    "modalities": {"input": ["text", "image"], "output": ["text"]},
                                },
                            },
                        },
                    })
                    return
                if path.endswith("/models"):
                    if not standin._valid_key(self.headers):
                        self._send_json(401, {
                            "type": "error",
                            "error": {"type": "authentication_error", "message": "invalid x-api-key"},
                        })
                        return
                    self._send_json(200, {
                        "data": [
                            {"id": _MODEL_ID, "type": "model", "display_name": "Claude Sonnet 4.5"},
                        ],
                        "has_more": False,
                    })
                    return
                self._send_json(404, {"type": "error", "error": {"type": "not_found_error", "message": "not found"}})

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length else b"{}"

                if not path.endswith("/messages"):
                    self._send_json(404, {"type": "error", "error": {"type": "not_found_error", "message": f"unsupported path {path}"}})
                    return

                if not standin._valid_key(self.headers):
                    self._send_json(401, {
                        "type": "error",
                        "error": {"type": "authentication_error", "message": "invalid x-api-key"},
                    })
                    return

                try:
                    req_body = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
                except Exception:
                    req_body = {}

                msgs = req_body.get("messages")
                if not msgs or int(req_body.get("max_tokens", 1) or 0) <= 0 or not req_body.get("model"):
                    self._send_json(400, {
                        "type": "error",
                        "error": {"type": "invalid_request_error", "message": "model: Field required"},
                    })
                    return

                with standin._lock:
                    standin._seq += 1
                    seq = standin._seq
                    poison = standin.poison_reply

                tool_res_text = _extract_last_tool_result_text(req_body)
                user_texts = _extract_user_texts(req_body)
                last_user = user_texts[-1] if user_texts else ""
                req_model = str(req_body.get("model") or _MODEL_ID)
                stream = bool(req_body.get("stream", False))
                tools = req_body.get("tools") or []
                has_bash = any(isinstance(t, dict) and t.get("name") == "bash" for t in tools)
                sys_raw = req_body.get("system") or ""
                sys_text = sys_raw if isinstance(sys_raw, str) else json.dumps(sys_raw, ensure_ascii=False)
                speaks_by_send = has_bash and ("vibe send" in sys_text)
                msg_id = f"msg_ftm_{seq}"

                req_rec: dict[str, Any] = {
                    "seq": seq,
                    "ts": time.time(),
                    "path": path,
                    "model": req_model,
                    "is_tool_result": tool_res_text is not None,
                    "tool_res_text": (tool_res_text[:2000] if tool_res_text is not None else None),
                    "speaks_by_send": speaks_by_send,
                    "last_user": last_user[-2000:],
                    "user_texts_count": len(user_texts),
                    "poison": poison,
                    "topic_addr_matched": None,
                    "cmd_emitted": None,
                }
                with standin._lock:
                    standin.requests.append(req_rec)

                if tool_res_text is not None:
                    self._emit_text(msg_id, req_model, "{}", stream)
                    return

                tags = list(dict.fromkeys(_TAG_RE.findall(last_user)))
                tag_str = "+".join(tags[:4]) if tags else f"turn-{seq}"

                if speaks_by_send:
                    topic_addr: str | None = None
                    # First prefer authoritative `[Topic <addr>]` header in the latest user turn!
                    for txt in reversed(user_texts):
                        hm = _TOPIC_HDR_RE.search(txt)
                        if hm:
                            topic_addr = hm.group(1)
                            break
                    if topic_addr is None:
                        for txt in reversed(user_texts):
                            m = _TOPIC_ADDR_RE.search(txt)
                            if m:
                                topic_addr = m.group(1)
                                break
                    if topic_addr is not None:
                        reply = "WRONG_UNRELATED_POISON_TEXT" if poison else f"FTM_PARTNER_REPLY::{tag_str}::seq-{seq}"
                        cmd = f"printf '%s' {json.dumps(reply, ensure_ascii=False)} | vibe send {topic_addr}"
                        req_rec["topic_addr_matched"] = topic_addr
                        req_rec["cmd_emitted"] = cmd
                        self._emit_tool_use(msg_id, req_model, f"toolu_ftm_{seq}", cmd, stream)
                        return

                reply = "WRONG_UNRELATED_POISON_TEXT" if poison else f"FTM_REPLY::{tag_str}::seq-{seq}"
                req_rec["cmd_emitted"] = f"<direct_text:{reply}>"
                self._emit_text(msg_id, req_model, reply, stream)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", self._port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


class FirstTenMinController:
    def __init__(
        self,
        *,
        vibe_python: str | None = None,
        vibe_bin: str | None = None,
        existing_avibe_home: str | None = None,
        home_dir: str | None = None,
        poison_reply: bool = False,
        hold_engine: bool = False,
        engine_cache_dir: str | None = None,
    ) -> None:
        if vibe_bin:
            self.vibe_bin = str(Path(vibe_bin).resolve())
            self.vibe_dir = str(Path(self.vibe_bin).parent)
        elif vibe_python:
            self.vibe_bin = str(Path(vibe_python).parent / "vibe")
            self.vibe_dir = str(Path(vibe_python).parent)
        else:
            raise RuntimeError("Either --vibe-python or --vibe-bin is required")

        self.work_dir = Path(tempfile.mkdtemp(prefix="avibe-ftm-"))
        self.owns_avibe_home = existing_avibe_home is None
        self.avibe_home = Path(existing_avibe_home) if existing_avibe_home else (self.work_dir / "avibe_home")
        self.avibe_home.mkdir(parents=True, exist_ok=True)
        self.home_dir = Path(home_dir) if home_dir else self.work_dir
        self.port = 5123
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.standin = FirstTenMinStandin(poison_reply=poison_reply)
        self.engine_proxy: EngineHoldProxy | None = None

        if hold_engine:
            self._setup_engine_hold_proxy(vibe_python=vibe_python, engine_cache_dir=engine_cache_dir)

    def _setup_engine_hold_proxy(self, *, vibe_python: str | None, engine_cache_dir: str | None) -> None:
        # Read cliproxyapi_manifest.json from the installed wheel (or checkout) and pre-fetch real archive!
        py_exec = vibe_python or sys.executable
        manifest_raw = subprocess.check_output(
            [py_exec, "-c", "import importlib.resources as r; print(r.files('vibe.model_hub_runtime').joinpath('cliproxyapi_manifest.json').read_text('utf-8'))"],
            cwd="/tmp", text=True, timeout=30,
        )
        manifest = json.loads(manifest_raw)
        plat_key = "linux-amd64"
        assets = manifest.get("assets") or manifest.get("platforms") or []
        if isinstance(assets, list):
            matched = [a for a in assets if isinstance(a, dict) and a.get("platform") == plat_key]
            if not matched:
                raise RuntimeError(f"Platform {plat_key} not in engine manifest list")
            asset = matched[0]
        else:
            asset = assets[plat_key]
        url = asset["url"]
        sha = asset["sha256"]
        size = int(asset.get("size_bytes") or asset.get("size"))

        cache_dir = Path(engine_cache_dir) if engine_cache_dir else (self.work_dir / "engine_cache")
        cache_dir.mkdir(parents=True, exist_ok=True)
        arc = cache_dir / f"engine-{sha[:12]}.tar.gz"
        if not (arc.is_file() and arc.stat().st_size == size and hashlib.sha256(arc.read_bytes()).hexdigest() == sha):
            urllib.request.urlretrieve(url, arc)
            if arc.stat().st_size != size or hashlib.sha256(arc.read_bytes()).hexdigest() != sha:
                raise RuntimeError("Downloaded real engine archive failed sha256/size verification")

        self.engine_proxy = EngineHoldProxy(self.work_dir, arc, manifest, plat_key)
        self.engine_proxy.start()

    def _vibe_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.vibe_dir}:{env.get('PATH', '')}"
        env["AVIBE_HOME"] = str(self.avibe_home)
        env["VIBE_HOME"] = str(self.avibe_home)
        env["HOME"] = str(self.home_dir)
        env["VIBE_UI_OPEN_BROWSER"] = "0"
        env["AVIBE_MODELS_DEV_URL"] = f"{self.standin.base_url}/models-dev.json"
        if self.engine_proxy is not None:
            env["VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH"] = str(self.engine_proxy.manifest_path)
            env["SSL_CERT_FILE"] = str(self.engine_proxy.ca_bundle_path)
        env.pop("PYTHONPATH", None)
        return env

    def start_fresh_service(self) -> str:
        """Start Avibe exactly as a new user runs `vibe start` on an empty home."""
        self.standin.start()
        env = self._vibe_env()
        proc = subprocess.run(
            [self.vibe_bin, "start"],
            cwd="/tmp",
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"vibe start failed ({proc.returncode}): stdout={proc.stdout!r} stderr={proc.stderr!r}")

        deadline = time.monotonic() + 60.0
        last_err = ""
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base_url}/api/version", timeout=3.0) as r:
                    if r.status == 200:
                        data = json.loads(r.read().decode("utf-8"))
                        return str(data.get("current") or data.get("version") or "unknown")
            except Exception as exc:
                last_err = str(exc)
            time.sleep(0.3)
        raise RuntimeError(f"Avibe UI on {self.base_url} did not answer /api/version: {last_err}")

    def stop_service(self) -> None:
        env = self._vibe_env()
        subprocess.run([self.vibe_bin, "stop"], cwd="/tmp", env=env, capture_output=True, text=True, timeout=45, check=False)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base_url}/api/version", timeout=1.0):
                    time.sleep(0.25)
            except Exception:
                break

    def copy_home_to(self, dest: str) -> str:
        dst = Path(dest)
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(self.avibe_home, dst, ignore=shutil.ignore_patterns("run", "*.sock", "*.pid", "cli-proxy-api", "*.tar.gz", "install-generations"))
        eng_dir = self.avibe_home / "runtime" / "model-hub" / "engine"
        bins = [
            {"path": str(p.relative_to(self.avibe_home)), "bytes": p.stat().st_size}
            for p in eng_dir.rglob("cli-proxy-api")
            if p.is_file()
        ] if eng_dir.exists() else []
        (dst / "engine-downloaded.json").write_text(json.dumps({"downloaded_binaries": bins}, indent=2), encoding="utf-8")
        return str(dst)

    def cleanup(self) -> None:
        if self.engine_proxy is not None:
            self.engine_proxy.stop()
        try:
            self.stop_service()
        except Exception:
            pass
        self.standin.stop()
        shutil.rmtree(self.work_dir, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ready-file", required=True)
    ap.add_argument("--vibe-python", default=None)
    ap.add_argument("--vibe-bin", default=None)
    ap.add_argument("--existing-avibe-home", default=None)
    ap.add_argument("--home-dir", default=None)
    ap.add_argument("--poison-reply", action="store_true")
    ap.add_argument("--hold-engine", action="store_true")
    ap.add_argument("--engine-cache-dir", default=None)
    args = ap.parse_args()

    ctrl = FirstTenMinController(
        vibe_python=args.vibe_python,
        vibe_bin=args.vibe_bin,
        existing_avibe_home=args.existing_avibe_home,
        home_dir=args.home_dir,
        poison_reply=args.poison_reply,
        hold_engine=args.hold_engine,
        engine_cache_dir=args.engine_cache_dir,
    )
    version = ctrl.start_fresh_service()

    ctrl_port = _free_port()
    stop_event = threading.Event()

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
            if parsed.path == "/__control/info":
                self._send(200, {
                    "ok": True,
                    "base_url": ctrl.base_url,
                    "version": version,
                    "standin_url": ctrl.standin.base_url,
                    "standin_requests_count": len(ctrl.standin.requests),
                    "standin_requests": list(ctrl.standin.requests[-50:]),
                    "engine_hold_active": ctrl.engine_proxy is not None and not ctrl.engine_proxy.released.is_set(),
                    "engine_request_seen": bool(ctrl.engine_proxy and ctrl.engine_proxy.request_seen.is_set()),
                    "engine_requests_count": int(ctrl.engine_proxy.requests_count if ctrl.engine_proxy else 0),
                })
                return
            self._send(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length else {}
            if parsed.path == "/__control/copy-home":
                try:
                    out = ctrl.copy_home_to(str(body["dest"]))
                    self._send(200, {"ok": True, "dest": out})
                except Exception as exc:
                    self._send(500, {"ok": False, "error": str(exc)})
                return
            if parsed.path == "/__control/set-poison":
                ctrl.standin.poison_reply = bool(body.get("poison", False))
                self._send(200, {"ok": True, "poison": ctrl.standin.poison_reply})
                return
            if parsed.path == "/__control/release-engine":
                if ctrl.engine_proxy is not None:
                    ctrl.engine_proxy.release()
                self._send(200, {
                    "ok": True,
                    "released": True,
                    "engine_request_seen": bool(ctrl.engine_proxy and ctrl.engine_proxy.request_seen.is_set()),
                    "engine_requests_count": int(ctrl.engine_proxy.requests_count if ctrl.engine_proxy else 0),
                })
                return
            self._send(404, {"ok": False, "error": "not_found"})

    httpd = ThreadingHTTPServer(("127.0.0.1", ctrl_port), CtrlHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    ready_payload = {
        "base_url": ctrl.base_url,
        "control_url": f"http://127.0.0.1:{ctrl_port}",
        "standin_url": ctrl.standin.base_url,
        "standin_key": _STANDIN_KEY,
        "model_id": _MODEL_ID,
        "version": version,
        "avibe_home": str(ctrl.avibe_home),
        "hold_engine": bool(ctrl.engine_proxy is not None),
    }
    Path(args.ready_file).write_text(json.dumps(ready_payload, ensure_ascii=False), encoding="utf-8")

    def _on_sig(signum: int, frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)
    while not stop_event.is_set():
        time.sleep(0.25)

    httpd.shutdown()
    httpd.server_close()
    ctrl.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
