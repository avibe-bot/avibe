"""Real-service harness for rc35 Row 6 (Points 1-6) verification.

Subclasses Rc34Row7Harness / Rc34Row7Instance without modifying any product file.
Supports four dedicated profiles:
  - r6_chat_on / r6_chat_off (Point 1: The Chat, queue, Stop now, quoting, draft w/ image over reload)
  - r6_contacts (Point 3: Contacts letters off, partner topics #6761 race, #6746 no My instances, #6659 New topic -> /chat/<id>)
  - r6_media16 (Point 4: picture + file + 16-minute idle check for browser & 4000x3000 partner model image)
  - r6_withdraw (Point 5: #6759 picture/file withdrawn in two open windows via real vibe send --withdraw during Turn)
"""

from __future__ import annotations

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.e2e.drivers.rc34_row7_harness import (  # noqa: E402
    Rc34Row7Harness,
    Rc34Row7Instance,
    _PARTNER_STANDIN_KEY,
    _PARTNER_STANDIN_MODEL,
    _disable_model_hub,
    _extract_anth_user_texts,
    _run_in_instance,
    _seed_partner_topics,
    _wire_partner_standin_via_local_api,
)

_TOPIC_ADDR_RE = re.compile(r"^\[Topic ([A-Za-z0-9_-]+)/\d+", re.MULTILINE)


def _summarize_request_images(body: dict[str, Any]) -> dict[str, Any]:
    """Extract every image block (media_type, decoded byte len, sha256) and any omitted notes."""
    images: list[dict[str, Any]] = []
    omitted_notes: list[str] = []
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if isinstance(content, str) else [])
        for b in blocks:
            if not isinstance(b, dict):
                continue
            btype = b.get("type")
            if btype == "image":
                src = b.get("source") if isinstance(b.get("source"), dict) else {}
                data = str(src.get("data") or "")
                images.append({
                    "media_type": str(src.get("media_type") or ""),
                    "b64_len": len(data),
                    "sha256": hashlib.sha256(data.encode("utf-8")).hexdigest()[:16],
                })
            elif btype == "text":
                txt = str(b.get("text") or "")
                if "omitted" in txt.lower() or "too large" in txt.lower() or "could not" in txt.lower():
                    omitted_notes.append(txt[:240])
            elif btype == "tool_result":
                tc = b.get("content")
                if isinstance(tc, list):
                    for sub in tc:
                        if isinstance(sub, dict) and sub.get("type") == "image":
                            src = sub.get("source") if isinstance(sub.get("source"), dict) else {}
                            data = str(src.get("data") or "")
                            images.append({
                                "media_type": str(src.get("media_type") or ""),
                                "b64_len": len(data),
                                "sha256": hashlib.sha256(data.encode("utf-8")).hexdigest()[:16],
                            })
    return {"images": images, "omitted_notes": omitted_notes}


def _extract_last_tool_result_text(body: dict[str, Any]) -> str | None:
    msgs = body.get("messages") or []
    if not msgs or not isinstance(msgs[-1], dict):
        return None
    content = msgs[-1].get("content")
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for b in content:
        if isinstance(b, dict) and b.get("type") == "tool_result":
            c = b.get("content")
            if isinstance(c, str):
                parts.append(c)
            elif isinstance(c, list):
                for sub in c:
                    if isinstance(sub, dict) and isinstance(sub.get("text"), str):
                        parts.append(sub["text"])
    return "\n".join(parts) if parts else None


class Row6AnthropicStandin:
    """Loopback Anthropic /v1/messages stand-in with:
      - Full raw image-block capture for Point 4(b) (4000x3000 before & after 16m),
      - Configurable delay_ms for Point 1 (2 queued follow-ups + Stop now mid-Turn),
      - Interactive step/gate queue for Point 5 (send picture/file -> hold Turn at gate ->
        execute real `vibe send --withdraw` inside the same Turn before anyone replies!).
    """

    def __init__(self, *, model_id: str = _PARTNER_STANDIN_MODEL, api_key: str = _PARTNER_STANDIN_KEY) -> None:
        self.model_id = model_id
        self.api_key = api_key
        self._lock = threading.Lock()
        self._seq = 0
        self.delay_ms = 0
        self.last_eof_seq = 0
        self.last_eof_ms = 0
        self.requests: list[dict[str, Any]] = []
        self.tool_results: list[dict[str, Any]] = []

        # Interactive gate for multi-step tool turns (Point 5)
        # Each item in _turn_script is a dict: {"cmd": "...", "hold_after": bool}
        self._turn_script: list[dict[str, Any]] = []
        self._gate_waiting = threading.Event()
        self._gate_release = threading.Event()
        self._gate_next_cmd: str | None = None
        self._gate_hold_again: bool = False

        standin = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _authed(self) -> bool:
                xk = self.headers.get("x-api-key") or ""
                auth = self.headers.get("Authorization") or ""
                return xk == standin.api_key or auth == f"Bearer {standin.api_key}"

            def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _send_sse(self, events: list[tuple[str, dict[str, Any]]]) -> None:
                chunks = "".join(
                    f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                    for ev, data in events
                ).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(chunks)))
                    self.end_headers()
                    self.wfile.write(chunks)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _emit_tool_use(self, msg_id: str, req_model: str, tool_id: str, cmd: str, stream: bool) -> None:
                if not stream:
                    self._send_json(200, {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": req_model,
                        "content": [{"type": "tool_use", "id": tool_id, "name": "bash", "input": {"command": cmd}}],
                        "stop_reason": "tool_use",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 12, "output_tokens": 8},
                    })
                    return
                input_json = json.dumps({"command": cmd}, ensure_ascii=False)
                self._send_sse([
                    ("message_start", {"type": "message_start", "message": {"id": msg_id, "type": "message", "role": "assistant", "model": req_model, "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 12, "output_tokens": 1}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": tool_id, "name": "bash", "input": {}}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": input_json}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 8}}),
                    ("message_stop", {"type": "message_stop"}),
                ])

            def _emit_text(self, msg_id: str, req_model: str, reply_text: str, stream: bool) -> None:
                if not stream:
                    self._send_json(200, {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": req_model,
                        "content": [{"type": "text", "text": reply_text}],
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 12, "output_tokens": 6},
                    })
                    return
                self._send_sse([
                    ("message_start", {"type": "message_start", "message": {"id": msg_id, "type": "message", "role": "assistant", "model": req_model, "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 12, "output_tokens": 1}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": reply_text}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 6}}),
                    ("message_stop", {"type": "message_stop"}),
                ])
                standin.last_eof_seq += 1
                standin.last_eof_ms = int(time.time() * 1000)

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/models-dev.json":
                    self._send_json(200, {
                        "anthropic": {
                            "id": "anthropic",
                            "name": "Anthropic",
                            "models": {
                                standin.model_id: {
                                    "id": standin.model_id,
                                    "name": "Claude Smoke Partner",
                                    "tool_call": True,
                                    "modalities": {"input": ["text", "image"], "output": ["text"]},
                                    "limit": {"context": 200000, "output": 8192},
                                }
                            },
                        }
                    })
                    return
                if path in ("/v1/models", "/models"):
                    if not self._authed():
                        self._send_json(401, {"type": "error", "error": {"type": "authentication_error", "message": "bad key"}})
                        return
                    self._send_json(200, {"data": [{"id": standin.model_id, "type": "model"}]})
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                length = int(self.headers.get("Content-Length") or "0")
                raw_bytes = self.rfile.read(length)
                body = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else {}
                if not self._authed():
                    self._send_json(401, {"type": "error", "error": {"type": "authentication_error", "message": "bad key"}})
                    return
                if path.endswith("/count_tokens"):
                    self._send_json(200, {"input_tokens": 16})
                    return
                if not path.endswith("/messages"):
                    self._send_json(404, {"error": "not_found"})
                    return

                img_summary = _summarize_request_images(body)
                tool_res_text = _extract_last_tool_result_text(body)
                user_texts = _extract_anth_user_texts(body)
                last_user_text = user_texts[-1] if user_texts else ""

                with standin._lock:
                    standin._seq += 1
                    seq = standin._seq
                    delay_ms = standin.delay_ms
                    standin.requests.append({
                        "seq": seq,
                        "ts": time.time(),
                        "model": body.get("model"),
                        "is_tool_result": tool_res_text is not None,
                        "last_user_text": last_user_text[-2000:],
                        "images": img_summary["images"],
                        "omitted_notes": img_summary["omitted_notes"],
                    })
                    if tool_res_text is not None:
                        standin.tool_results.append({"seq": seq, "ts": time.time(), "text": tool_res_text})

                req_model = str(body.get("model") or standin.model_id)
                msgs = body.get("messages") or []
                tools = body.get("tools") or []
                has_bash = any(isinstance(t, dict) and t.get("name") == "bash" for t in tools)
                msg_id = f"msg_r6_{seq}"
                stream = bool(body.get("stream", False))

                # Apply configured delay on non-tool-result turns so queued follow-ups + Stop now can be exercised
                if tool_res_text is None and delay_ms > 0:
                    deadline = time.monotonic() + (delay_ms / 1000.0)
                    while time.monotonic() < deadline:
                        time.sleep(0.05)

                # Interactive scripted tool turns (Point 5)
                if has_bash:
                    next_step: dict[str, Any] | None = None
                    if tool_res_text is not None and standin._gate_hold_again:
                        # Pause this Turn cleanly at the gate until test releases with next_cmd (or None to finish)
                        standin._gate_release.clear()
                        standin._gate_waiting.set()
                        standin._gate_release.wait(timeout=90.0)
                        standin._gate_waiting.clear()
                        with standin._lock:
                            cmd = standin._gate_next_cmd
                            hold = standin._gate_hold_again
                            standin._gate_next_cmd = None
                        if cmd:
                            self._emit_tool_use(msg_id, req_model, f"toolu_r6_{seq}", cmd, stream)
                            return
                        self._emit_text(msg_id, req_model, "done", stream)
                        return

                    if tool_res_text is None:
                        with standin._lock:
                            if standin._turn_script:
                                next_step = standin._turn_script.pop(0)
                                standin._gate_hold_again = bool(next_step.get("hold_after", False))
                        if next_step is not None:
                            self._emit_tool_use(msg_id, req_model, f"toolu_r6_{seq}", str(next_step["cmd"]), stream)
                            return

                    # Default partner-room speaks_by_send behavior: echo the user's tag back via `vibe send <addr>`
                    if tool_res_text is None:
                        topic_addr: str | None = None
                        for txt in reversed(user_texts):
                            m = _TOPIC_ADDR_RE.search(txt)
                            if m:
                                topic_addr = m.group(1)
                                break
                        if topic_addr is not None:
                            last_msg_texts = _extract_anth_user_texts({"messages": [msgs[-1]]}) if msgs else user_texts[-2:]
                            tags = list(dict.fromkeys(re.findall(r"R6_[A-Za-z0-9_:-]+", "\n".join(last_msg_texts))))
                            if not tags:
                                tags = list(dict.fromkeys(re.findall(r"R6_[A-Za-z0-9_:-]+", "\n".join(user_texts[-4:]))))
                            tag_str = "+".join(tags) if tags else f"turn-{seq}"
                            reply = f"PARTNER_REPLY::{tag_str}::seq-{seq}"
                            cmd = f"printf '%s' {json.dumps(reply)} | vibe send {topic_addr}"
                            self._emit_tool_use(msg_id, req_model, f"toolu_r6_{seq}", cmd, stream)
                            return

                if tool_res_text is not None:
                    self._emit_text(msg_id, req_model, "done", stream)
                    return

                last_msg_texts = _extract_anth_user_texts({"messages": [msgs[-1]]}) if msgs else user_texts[-2:]
                tags = list(dict.fromkeys(re.findall(r"R6_[A-Za-z0-9_:-]+", "\n".join(last_msg_texts))))
                if not tags:
                    tags = list(dict.fromkeys(re.findall(r"R6_[A-Za-z0-9_:-]+", "\n".join(user_texts[-4:]))))
                tag_str = "+".join(tags) if tags else f"turn-{seq}"
                self._emit_text(msg_id, req_model, f"PARTNER_REPLY::{tag_str}::seq-{seq}", stream)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._gate_release.set()
        self._server.shutdown()
        self._server.server_close()

    def set_config(self, *, delay_ms: int | None = None, reset_requests: bool = False) -> None:
        with self._lock:
            if delay_ms is not None:
                self.delay_ms = max(0, int(delay_ms))
            if reset_requests:
                self.requests.clear()
                self.tool_results.clear()

    def queue_script(self, steps: list[dict[str, Any]]) -> None:
        with self._lock:
            self._turn_script.extend(steps)

    def wait_for_gate(self, timeout: float = 30.0) -> bool:
        return self._gate_waiting.wait(timeout=timeout)

    def release_gate(self, *, cmd: str | None = None, hold_after: bool = False) -> None:
        with self._lock:
            self._gate_next_cmd = cmd
            self._gate_hold_again = hold_after
        self._gate_release.set()


def _seed_r6_chat(inst: Rc34Row7Instance, *, topic_list_enabled: bool) -> dict[str, Any]:
    seed_code = f"""
import json, struct, zlib
from pathlib import Path
from core.bots import BotService
from storage import messages_service as svc, projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine

work_dir = Path({str(inst.work_dir)!r})
media_dir = work_dir / "r6_chat_media"
media_dir.mkdir(parents=True, exist_ok=True)

def make_png(w: int, h: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw.extend((40 + (x * 2 % 180), 140, 210, 255))
    return (
        b"\\x89PNG\\r\\n\\x1a\\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw)))
        + chunk(b"IEND", b"")
    )

draft_pic = media_dir / "draft-attach.png"
draft_pic.write_bytes(make_png(120, 90))

engine = get_cached_sqlite_engine()
topic_list_setting.apply(engine, {{"enabled": {topic_list_enabled!r}}})
with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None
    chat_id = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="vibey",
        agent_name="vibey",
        model={_PARTNER_STANDIN_MODEL!r},
        title="Row6 Point 1 Chat",
        visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=smoke_scope_id, session_id=chat_id, platform="avibe", author="user", message_type="user", text="Initial check question")
    msg_quote_target = svc.append(
        conn,
        scope_id=smoke_scope_id,
        session_id=chat_id,
        platform="avibe",
        author="agent",
        message_type="result",
        text="Gamma opening line from partner. Delta picked sentence for quote check.",
    )
    svc.mark_session_read(conn, chat_id)

print(json.dumps({{
    "chat_id": chat_id,
    "topic_list_enabled": {topic_list_enabled!r},
    "draft_pic_path": str(draft_pic),
    "quote_target_id": msg_quote_target["id"],
    "quote_whole_lead": "Gamma opening line from partner.",
    "quote_picked": "Delta picked sentence for quote check.",
}}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="r6_seed_chat")
    if code != 0:
        raise RuntimeError(f"r6_chat seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_r6_media16(inst: Rc34Row7Instance) -> dict[str, Any]:
    seed_code = f"""
import hashlib, json
from pathlib import Path
from PIL import Image, ImageDraw
from core.bots import BotService
from core.workbench_media import rewrite_agent_media
from storage import messages_service as svc, projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine

work_dir = Path({str(inst.work_dir)!r})
media_dir = work_dir / "r6_media16"
media_dir.mkdir(parents=True, exist_ok=True)

# Genuine 4000x3000 RGB PNG (exceeds MAX_IMAGE_SIDE=2000 so image_limits.py truly downscales & caches it!)
huge_path = media_dir / "huge-4000x3000.png"
img = Image.new("RGB", (4000, 3000), (24, 118, 178))
draw = ImageDraw.Draw(img)
draw.rectangle([200, 200, 3800, 2800], outline=(245, 210, 70), width=40)
draw.rectangle([800, 600, 3200, 2400], fill=(42, 168, 130))
img.save(huge_path, format="PNG", compress_level=1)

notes_bytes = b"Row 6 Point 4 verification document.\\nLine 2: sha256 download parity check.\\n"
notes_path = media_dir / "r6-notes.txt"
notes_path.write_bytes(notes_bytes)
notes_sha256 = hashlib.sha256(notes_bytes).hexdigest()

engine = get_cached_sqlite_engine()
getattr(topic_list_setting, "ensure_migrated", lambda e: None)(engine)
with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None
    media_chat_id = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="claude",
        agent_name="claude",
        title="Row6 Media 16m Chat",
        visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=smoke_scope_id, session_id=media_chat_id, platform="avibe", author="user", message_type="user", text="Send picture and file")
    raw_md = (
        "Here are the 4000x3000 picture and the notes file:\\n\\n"
        f"![huge-4000x3000.png](file://{{huge_path}})\\n\\n"
        f"[r6-notes.txt](file://{{notes_path}})"
    )
    rewritten = rewrite_agent_media(conn, scope_id=smoke_scope_id, session_id=media_chat_id, text=raw_md)
    svc.append(conn, scope_id=smoke_scope_id, session_id=media_chat_id, platform="avibe", author="agent", message_type="result", text=rewritten)
    svc.mark_session_read(conn, media_chat_id)
    svc.mark_session_read(conn, "ses_main")

print(json.dumps({{
    "media_chat_id": media_chat_id,
    "partner_chat_id": "ses_main",
    "huge_png_path": str(huge_path),
    "huge_png_size": huge_path.stat().st_size,
    "notes_name": "r6-notes.txt",
    "notes_sha256": notes_sha256,
}}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="r6_seed_media16")
    if code != 0:
        raise RuntimeError(f"r6_media16 seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_r6_withdraw(inst: Rc34Row7Instance) -> dict[str, Any]:
    seed_code = f"""
import json, struct, zlib
from pathlib import Path
from core.bots import BotService
from storage import messages_service as svc, topic_list_setting
from storage.db import get_cached_sqlite_engine

work_dir = Path({str(inst.work_dir)!r})
media_dir = work_dir / "r6_withdraw_media"
media_dir.mkdir(parents=True, exist_ok=True)

def make_png(w: int, h: int, r0: int, g0: int, b0: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw.extend((r0, g0, b0, 255))
    return (
        b"\\x89PNG\\r\\n\\x1a\\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw)))
        + chunk(b"IEND", b"")
    )

pic_path = media_dir / "plot.png"
pic_path.write_bytes(make_png(160, 120, 60, 165, 190))
file_path = media_dir / "report.txt"
file_path.write_bytes(b"Confidential report for #6759 withdrawal check.\\n")

engine = get_cached_sqlite_engine()
getattr(topic_list_setting, "ensure_migrated", lambda e: None)(engine)
with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    svc.mark_session_read(conn, "ses_main")

print(json.dumps({{
    "chat_id": "ses_main",
    "pic_uri": pic_path.resolve().as_uri(),
    "pic_path": str(pic_path.resolve()),
    "file_uri": file_path.resolve().as_uri(),
    "file_path": str(file_path.resolve()),
    "file_name": "report.txt",
}}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="r6_seed_withdraw")
    if code != 0:
        raise RuntimeError(f"r6_withdraw seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


class Rc35Row6Instance(Rc34Row7Instance):
    _r6_standin: Row6AnthropicStandin | None = None

    def _want_partner_standin(self) -> bool:
        return (
            self.profile in ("r6_chat_on", "r6_chat_off", "r6_media16", "r6_withdraw", "partner_topics")
            and self._staged_engine_dir() is not None
        )

    def _seed_config_and_state(self) -> None:
        if self.profile in ("r6_chat_on", "r6_chat_off", "r6_contacts", "r6_media16", "r6_withdraw"):
            # Bypass Rc34Row7Instance._seed_config_and_state profile switch and run base + staged engine + our seed
            from tests.e2e.drivers.browser_main_flow_harness import IsolatedAvibeInstance

            IsolatedAvibeInstance._seed_config_and_state(self)
            self._install_vibe_shim()
            staged = self._staged_engine_dir() if self._want_partner_standin() else None
            if staged is not None:
                dst = self.avibe_home / "runtime" / "model-hub" / "engine"
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(staged, dst)
                old_prefix = str(staged.resolve())
                new_prefix = str(dst.resolve())
                for jf in dst.rglob("*.json"):
                    try:
                        raw_j = jf.read_text(encoding="utf-8")
                    except OSError:
                        continue
                    if old_prefix in raw_j or str(staged) in raw_j:
                        jf.write_text(
                            raw_j.replace(old_prefix, new_prefix).replace(str(staged), new_prefix),
                            encoding="utf-8",
                        )
            else:
                _disable_model_hub(self.avibe_home)

            if self.profile == "r6_chat_on":
                self.seed_meta = _seed_r6_chat(self, topic_list_enabled=True)
            elif self.profile == "r6_chat_off":
                self.seed_meta = _seed_r6_chat(self, topic_list_enabled=False)
            elif self.profile == "r6_contacts":
                self.seed_meta = _seed_partner_topics(self, topics_enabled=True)
            elif self.profile == "r6_media16":
                self.seed_meta = _seed_r6_media16(self)
            elif self.profile == "r6_withdraw":
                self.seed_meta = _seed_r6_withdraw(self)

            if self._want_partner_standin():
                py_model = "\n".join([
                    "from storage.db import get_cached_sqlite_engine",
                    "eng = get_cached_sqlite_engine()",
                    "with eng.begin() as c:",
                    f"    c.exec_driver_sql('UPDATE agents SET model=? WHERE id=(SELECT agent_id FROM agent_sessions WHERE id=?)', ({_PARTNER_STANDIN_MODEL!r}, 'ses_main'))",
                    f"    c.exec_driver_sql('UPDATE agent_sessions SET model=? WHERE id=?', ({_PARTNER_STANDIN_MODEL!r}, 'ses_main'))",
                ])
                code, out, err = _run_in_instance(self, [sys.executable, "-c", py_model], tag="set_r6_partner_model")
                if code != 0:
                    raise RuntimeError(f"set_r6_partner_model failed: {err}")
        else:
            super()._seed_config_and_state()

    def _child_env(self, role_tag: str) -> dict[str, str]:
        env = super()._child_env(role_tag)
        if self._r6_standin is not None:
            env["AVIBE_MODELS_DEV_URL"] = f"{self._r6_standin.url}/models-dev.json"
        return env

    def start(self) -> None:
        if self.profile in ("r6_chat_on", "r6_chat_off", "r6_media16", "r6_withdraw"):
            from tests.e2e.drivers.browser_main_flow_harness import IsolatedAvibeInstance

            if self._want_partner_standin():
                standin = Row6AnthropicStandin()
                standin.start()
                self._r6_standin = standin
            IsolatedAvibeInstance.start(self)
            # Wait for controller (`main.py`) to bind its AF_UNIX dispatch socket before handing ready.json to Playwright!
            sock_deadline = time.monotonic() + 30.0
            while time.monotonic() < sock_deadline and not self.dispatch_socket_path.exists():
                time.sleep(0.2)
            if self._r6_standin is not None:
                _wire_partner_standin_via_local_api(self.ui_port, self._r6_standin)  # type: ignore[arg-type]
                self.seed_meta["partner_live_ready"] = True
        else:
            super().start()

    def stop(self) -> None:
        if self._r6_standin is not None:
            try:
                self._r6_standin.stop()
            except Exception:
                pass
            self._r6_standin = None
        super().stop()


class Rc35Row6Harness(Rc34Row7Harness):
    def __init__(self, *, host_a: str = "inst-a.localhost", profile: str = "r6_chat_on") -> None:
        super().__init__(host_a=host_a, profile=profile)
        orig = self.instances["a"]
        inst = Rc35Row6Instance(
            tag=orig.tag,
            public_host=orig.public_host,
            instance_id=orig.instance_id,
            client_id=orig.client_id,
            subject=orig.subject,
            email=orig.email,
            root_dir=orig.root_dir,
            idp=orig.idp,
            cert_path=orig.cert_path,
            key_path=orig.key_path,
            egress_log_path=orig.egress_log_path,
            stop_event=orig.stop_event,
            sock_prefix=orig.sock_prefix,
        )
        inst.profile = profile
        self.instances["a"] = inst

    def _start_control_server(self) -> None:
        harness = self
        super()._start_control_server()
        assert self._control_server is not None
        orig_handler_cls = self._control_server.RequestHandlerClass

        class Row6Handler(orig_handler_cls):  # type: ignore[valid-type, misc]
            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/__control/service-logs":
                    inst = harness.instances["a"]
                    out_logs = {}
                    for name in ("ui_server.log", "controller.log"):
                        lp = inst.root_dir / name
                        if lp.exists():
                            out_logs[name] = lp.read_text(encoding="utf-8", errors="replace")[-4000:]
                    self._send_json(200, {"ok": True, "logs": out_logs})
                    return
                if parsed.path == "/__control/standin-requests":
                    inst = harness.instances["a"]
                    st: Row6AnthropicStandin | None = getattr(inst, "_r6_standin", None)
                    if st is None:
                        self._send_json(200, {"ok": False, "requests": [], "tool_results": []})
                        return
                    with st._lock:
                        self._send_json(200, {
                            "ok": True,
                            "requests": list(st.requests),
                            "tool_results": list(st.tool_results),
                        })
                    return
                super().do_GET()

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                inst = harness.instances["a"]
                st: Row6AnthropicStandin | None = getattr(inst, "_r6_standin", None)

                if parsed.path == "/__control/standin-config":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    if st is not None:
                        st.set_config(
                            delay_ms=body.get("delay_ms"),
                            reset_requests=bool(body.get("reset_requests", False)),
                        )
                    self._send_json(200, {"ok": st is not None, "delay_ms": st.delay_ms if st else None})
                    return

                if parsed.path == "/__control/standin-script":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    if st is not None:
                        st.queue_script(list(body.get("steps") or []))
                    self._send_json(200, {"ok": st is not None})
                    return

                if parsed.path == "/__control/standin-wait-gate":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    timeout = float(body.get("timeout", 30.0))
                    reached = st.wait_for_gate(timeout=timeout) if st is not None else False
                    with (st._lock if st else threading.Lock()):
                        tr = list(st.tool_results) if st else []
                    self._send_json(200, {"ok": reached, "tool_results": tr})
                    return

                if parsed.path == "/__control/standin-release":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    if st is not None:
                        st.release_gate(
                            cmd=body.get("cmd"),
                            hold_after=bool(body.get("hold_after", False)),
                        )
                    self._send_json(200, {"ok": st is not None})
                    return

                super().do_POST()

        self._control_server.RequestHandlerClass = Row6Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run rc35 Row 6 real-service harness.")
    parser.add_argument("--host-a", default="inst-a.localhost")
    parser.add_argument(
        "--profile",
        default="r6_chat_on",
        choices=("r6_chat_on", "r6_chat_off", "r6_contacts", "r6_media16", "r6_withdraw"),
    )
    parser.add_argument("--ready-file", default="")
    args = parser.parse_args(argv)

    stop_event = threading.Event()
    harness = Rc35Row6Harness(host_a=args.host_a, profile=args.profile)

    def _handle_stop(signum: int, _frame: Any) -> None:
        stop_event.set()
        raise KeyboardInterrupt(f"signal {signum}")

    import signal as _sig

    _sig.signal(_sig.SIGTERM, _handle_stop)
    _sig.signal(_sig.SIGINT, _handle_stop)

    try:
        harness.start()
        payload = json.dumps(harness.public_info())
        if args.ready_file:
            Path(args.ready_file).write_text(payload, encoding="utf-8")
        print(payload, flush=True)
        while not stop_event.is_set():
            stop_event.wait(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        harness.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
