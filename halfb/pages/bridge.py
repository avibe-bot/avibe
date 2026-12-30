#!/usr/bin/env python3
"""Loopback control bridge wrapping Prober's halfb/kit.py + halfb/tape.py for Playwright.

Starts the installed #6972 service on http://127.0.0.1:5123 (via kit.start) and
exposes a tiny loopback HTTP control API on http://127.0.0.1:18973 so Chromium
and WebKit tests can adjust tape.PACE, synchronize HOLD-SECOND/GO, inspect
tape.SEEN, create chats, and wait for idle without modifying any of Prober's files.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time
import urllib.parse

HALFB_DIR = Path(__file__).resolve().parents[1]
if str(HALFB_DIR) not in sys.path:
    sys.path.insert(0, str(HALFB_DIR))

import kit  # noqa: E402
import tape  # noqa: E402

CTRL_PORT = int(os.environ.get("HALFB_PAGES_CTRL_PORT", "18973"))


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: bridge.py VENV WORKDIR", file=sys.stderr)
        return 2
    venv = sys.argv[1]
    work = Path(sys.argv[2]).resolve()
    work.mkdir(parents=True, exist_ok=True)
    ready_file = work / "bridge-ready.json"
    if ready_file.exists():
        ready_file.unlink()

    svc = kit.start(venv, work)
    stop_event = threading.Event()

    # Record runtime provenance of the installed wheel python
    import importlib.metadata
    import vibe
    from vibe.ui_server import get_ui_dist_path

    runtime_info = {
        "vibe_file": str(vibe.__file__),
        "ui_dist": str(get_ui_dist_path().resolve()),
        "version": importlib.metadata.version("avibe-os"),
        "service_version": svc.version,
        "base_url": kit.BASE,
        "tape_port": kit.PORT,
        "model": kit.MODEL,
    }

    expected_raw = json.loads((HALFB_DIR / "expected6972.json").read_text(encoding="utf-8"))
    parts_map = {k: list(v) for k, v in tape.rp.PARTS.items()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            n = int(self.headers.get("Content-Length") or "0")
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/ready":
                self._send(200, {"ok": True, "runtime_info": runtime_info})
                return
            if parsed.path == "/expected":
                self._send(200, {"ok": True, "expected": expected_raw, "parts": parts_map})
                return
            if parsed.path == "/seen":
                since = int((qs.get("since") or ["0"])[0])
                self._send(200, {"ok": True, "total": len(tape.SEEN), "seen": tape.SEEN[since:]})
                return
            if parsed.path == "/chat-state":
                chat = (qs.get("chat") or [""])[0]
                page_msgs = svc.page(chat)
                groups = svc.api(f"sessions/{chat}/activity").get("groups", [])
                details = [
                    svc.api(f"sessions/{chat}/activity?group_id={urllib.parse.quote(g['id'])}")
                    for g in groups
                ]
                inbox = svc.api("inbox")
                rows = svc.rows(
                    "SELECT id, author, type, context_seq, content_text, metadata_json FROM messages WHERE session_id=? ORDER BY rowid",
                    chat,
                )
                self._send(200, {
                    "ok": True,
                    "page": page_msgs,
                    "activity": groups,
                    "details": details,
                    "inbox": inbox,
                    "rows": rows,
                })
                return
            self._send(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            body = self._read_json()
            try:
                if parsed.path == "/pace":
                    tape.PACE[0] = float(body.get("pace", 0.03))
                    self._send(200, {"ok": True, "pace": tape.PACE[0]})
                    return
                if parsed.path == "/hold/reset":
                    tape.GO.clear()
                    tape.HELD.clear()
                    self._send(200, {"ok": True})
                    return
                if parsed.path == "/hold/wait":
                    timeout = float(body.get("timeout", 60))
                    ok = tape.HELD.wait(timeout)
                    self._send(200, {"ok": ok, "held": tape.HELD.is_set(), "seen_total": len(tape.SEEN)})
                    return
                if parsed.path == "/hold/go":
                    tape.GO.set()
                    self._send(200, {"ok": True})
                    return
                if parsed.path == "/new-chat":
                    title = str(body.get("title") or "Half B Pages")
                    chat_id = svc.new_chat(title)
                    self._send(200, {"ok": True, "chat_id": chat_id})
                    return
                if parsed.path == "/idle":
                    chat = str(body["chat"])
                    timeout = float(body.get("timeout", 90))
                    svc.idle(chat, seconds=timeout)
                    self._send(200, {"ok": True})
                    return
                if parsed.path == "/shutdown":
                    self._send(200, {"ok": True})
                    stop_event.set()
                    return
                self._send(404, {"ok": False, "error": "not_found"})
            except Exception as exc:
                self._send(500, {"ok": False, "error": repr(exc)})

    server = ThreadingHTTPServer(("127.0.0.1", CTRL_PORT), Handler)

    def _sig(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    ready_payload = {
        "ctrl_url": f"http://127.0.0.1:{CTRL_PORT}",
        "base_url": kit.BASE,
        "runtime_info": runtime_info,
    }
    ready_file.write_text(json.dumps(ready_payload, indent=2) + "\n", encoding="utf-8")
    print(f"BRIDGE_READY {json.dumps(ready_payload)}", flush=True)

    try:
        while not stop_event.is_set():
            time.sleep(0.25)
    finally:
        tape.GO.set()
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            svc.stop()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
