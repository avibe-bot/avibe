#!/usr/bin/env python3
"""Local HTTP server and simulator helper for the passkey PRF probe."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import subprocess
import threading
from urllib.parse import parse_qs, urlparse


SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


class ProbeState:
    def __init__(self, udid: str, web_dir: Path, state_dir: Path, shot_dir: Path) -> None:
        self.udid = udid
        self.web_dir = web_dir
        self.state_dir = state_dir
        self.shot_dir = shot_dir
        self.lock = threading.Lock()
        self.reports_by_seq: dict[str, dict] = {}
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.shot_dir.mkdir(parents=True, exist_ok=True)

    def record_report(self, payload: dict) -> None:
        seq = str(payload.get("seq", ""))
        with self.lock:
            self.reports_by_seq[seq] = payload
            with (self.state_dir / "reports.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, sort_keys=True) + "\n")
        # Public log line: omit credIdB64Url; print only sanitized test metrics and fixed error names.
        safe = {
            k: payload.get(k)
            for k in ("seq", "case", "mode", "variant", "ok", "idLen", "idTag", "prfEnabled", "uv", "fp", "fp2", "errName", "transports")
            if k in payload and payload.get(k) != ""
        }
        print(f"[probe-report] {json.dumps(safe, sort_keys=True)}", flush=True)
        if not payload.get("ok") and payload.get("errMessage"):
            msg = str(payload["errMessage"]).replace("\n", " ").strip()[:200]
            print(f"[probe-error-msg] seq={seq} case={payload.get('case')} msg={msg}", flush=True)


def run_simctl(args: list[str], timeout: int = 30) -> tuple[int, str]:
    proc = subprocess.run(
        ["/usr/bin/xcrun", "simctl", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, (proc.stdout or "").strip()


def make_handler(state: ProbeState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, obj: dict) -> None:
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                body = (state.web_dir / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/health":
                self._send_json(200, {"ok": True})
                return

            if parsed.path == "/api/report":
                qs = parse_qs(parsed.query)
                seq = (qs.get("seq") or [""])[0]
                with state.lock:
                    rep = state.reports_by_seq.get(seq)
                if rep is None:
                    self._send_json(404, {"found": False})
                else:
                    self._send_json(200, {"found": True, "report": rep})
                return

            if parsed.path == "/api/kv":
                kv_path = state.state_dir / "kv.json"
                if not kv_path.exists():
                    self._send_json(200, {})
                    return
                try:
                    data = json.loads(kv_path.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
                self._send_json(200, data if isinstance(data, dict) else {})
                return

            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b""

            if parsed.path == "/api/report":
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"ok": False})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"ok": False})
                    return
                state.record_report(payload)
                self._send_json(200, {"ok": True})
                return

            if parsed.path == "/api/sim/open":
                qs = parse_qs(parsed.query)
                url = (qs.get("url") or [""])[0]
                if not url.startswith("http://localhost:"):
                    self._send_json(400, {"ok": False, "error": "bad_url"})
                    return
                rc, out = run_simctl(["openurl", state.udid, url], timeout=45)
                print(f"[sim-open] rc={rc} seq_hint={url.split('#')[0]}", flush=True)
                self._send_json(200 if rc == 0 else 500, {"ok": rc == 0, "rc": rc, "out": out[:200]})
                return

            if parsed.path == "/api/sim/biometrics/match":
                rc1, out1 = run_simctl(
                    ["spawn", state.udid, "notifyutil", "-p", "com.apple.BiometricKit_Sim.pearl.match"],
                    timeout=15,
                )
                rc2, out2 = run_simctl(
                    ["spawn", state.udid, "notifyutil", "-p", "com.apple.BiometricKit_Sim.fingerTouch.match"],
                    timeout=15,
                )
                print(f"[sim-biometrics-match] pearl_rc={rc1} finger_rc={rc2}", flush=True)
                self._send_json(200, {"ok": rc1 == 0 or rc2 == 0, "pearl_rc": rc1, "finger_rc": rc2, "out": (out1 + " " + out2).strip()[:200]})
                return

            if parsed.path == "/api/sim/screenshot":
                qs = parse_qs(parsed.query)
                name = (qs.get("name") or ["shot"])[0]
                if not SAFE_NAME.fullmatch(name):
                    name = "shot"
                target = state.shot_dir / f"{name}.png"
                rc, out = run_simctl(["io", state.udid, "screenshot", str(target)], timeout=20)
                print(f"[sim-shot] name={name} rc={rc}", flush=True)
                self._send_json(200 if rc == 0 else 500, {"ok": rc == 0, "rc": rc, "out": out[:200]})
                return

            if parsed.path == "/api/kv":
                try:
                    incoming = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"ok": False})
                    return
                if not isinstance(incoming, dict):
                    self._send_json(400, {"ok": False})
                    return
                kv_path = state.state_dir / "kv.json"
                with state.lock:
                    current = {}
                    if kv_path.exists():
                        try:
                            current = json.loads(kv_path.read_text(encoding="utf-8"))
                        except Exception:
                            current = {}
                    if not isinstance(current, dict):
                        current = {}
                    current.update(incoming)
                    kv_path.write_text(json.dumps(current, indent=2, sort_keys=True), encoding="utf-8")
                self._send_json(200, {"ok": True})
                return

            if parsed.path == "/api/log":
                text = raw.decode("utf-8", errors="replace").strip()
                if text:
                    for line in text.splitlines()[:80]:
                        print(f"[uitest] {line[:600]}", flush=True)
                self._send_json(200, {"ok": True})
                return

            self._send_json(404, {"error": "not_found"})

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--udid", required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--shot-dir", type=Path, required=True)
    args = parser.parse_args()

    state = ProbeState(args.udid, args.web_dir, args.state_dir, args.shot_dir)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    print(f"[probe-server] listening on http://localhost:{args.port} udid={args.udid}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
