"""Scoped HTTPS fixture for VoiceOwnRouteProbeTests.

Generates a disposable root CA and leaf certificate for ``voice-probe.avibe.test``,
clones an owned simulator with the root CA trusted, and serves a local HTTPS/1.1
endpoint plus a localhost control stats endpoint.
"""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time


PREFIX = "AvibeTests/VoiceOwnRouteProbeTests/testVoiceNonPersistentRouteFailClosedAndPoolIsolation"
PROBE_HOST = "voice-probe.avibe.test"


class _ProbeState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, object]] = []
        self.connections = 0

    def note_connection(self) -> None:
        with self.lock:
            self.connections += 1

    def note_request(
        self,
        method: str,
        path: str,
        status: int,
        has_session_cookie: bool,
        has_csrf: bool,
    ) -> None:
        with self.lock:
            self.requests.append(
                {
                    "method": method,
                    "path": path,
                    "status": status,
                    "cookie": has_session_cookie,
                    "csrf": has_csrf,
                }
            )

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            return {
                "connections": self.connections,
                "count": len(self.requests),
                "requests": list(self.requests),
            }


class _CountingTLSServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, ssl_ctx: ssl.SSLContext, state: _ProbeState):
        self.probe_state = state
        super().__init__(server_address, handler_cls)
        self.socket = ssl_ctx.wrap_socket(self.socket, server_side=True)

    def get_request(self):
        conn, addr = super().get_request()
        self.probe_state.note_connection()
        return conn, addr


def _make_https_handler(state: _ProbeState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            return

        def _has_session(self) -> bool:
            cookie = self.headers.get("Cookie", "")
            return "__Host-vibe_remote_session=probe-session" in cookie

        def _send_json(self, status: int, obj: dict[str, object], extra_headers: list[tuple[str, str]] | None = None) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers:
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, status: int, html: str) -> None:
            body = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path_only = self.path.split("?", 1)[0]
            has_session = self._has_session()
            if path_only == "/api/csrf-token":
                state.note_request("GET", path_only, 200, has_session, False)
                self._send_json(
                    200,
                    {"csrf_token": "probe-csrf"},
                    [("Set-Cookie", "vibe_csrf_token=probe-csrf; Path=/; Secure")],
                )
                return
            if path_only == "/api/asr/status":
                if not has_session:
                    state.note_request("GET", path_only, 401, False, False)
                    self._send_json(401, {"error": "remote_access_login_required"})
                    return
                state.note_request("GET", path_only, 200, True, False)
                self._send_json(
                    200,
                    {"available": True, "consent": "granted", "client_message_id_hours": 24},
                )
                return
            if path_only == "/page":
                state.note_request("GET", path_only, 200, has_session, False)
                self._send_html(200, "<!doctype html><html><body>probe page</body></html>")
                return
            if path_only == "/api/ping":
                state.note_request("GET", self.path, 200, has_session, False)
                self._send_json(200, {"ok": True, "path": self.path})
                return
            state.note_request("GET", path_only, 404, has_session, False)
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            path_only = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 0:
                _ = self.rfile.read(min(length, 256 * 1024))
            has_session = self._has_session()
            has_csrf = self.headers.get("X-Vibe-CSRF-Token") == "probe-csrf"
            if path_only == "/api/asr/transcribe":
                if not has_session:
                    state.note_request("POST", path_only, 401, False, has_csrf)
                    self._send_json(401, {"error": "remote_access_login_required"})
                    return
                if not has_csrf:
                    state.note_request("POST", path_only, 403, True, False)
                    self._send_json(403, {"error": "csrf_invalid"})
                    return
                state.note_request("POST", path_only, 200, True, True)
                self._send_json(200, {"text": "probe words"})
                return
            state.note_request("POST", path_only, 404, has_session, has_csrf)
            self._send_json(404, {"error": "not_found"})

    return Handler


def _make_ctrl_handler(state: _ProbeState):
    class CtrlHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            body = json.dumps(state.snapshot()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return CtrlHandler


def _generate_certs(root: Path) -> tuple[Path, Path, Path]:
    ca_cnf = root / "ca.cnf"
    ca_key = root / "ca-key.pem"
    ca_cert = root / "ca-cert.pem"
    leaf_cnf = root / "leaf.cnf"
    leaf_key = root / "leaf-key.pem"
    leaf_csr = root / "leaf.csr"
    leaf_cert = root / "leaf-cert.pem"

    ca_cnf.write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=v3_ca\nprompt=no\n"
        "[dn]\nCN=Avibe Voice Route Probe Root CA\n"
        "[v3_ca]\nbasicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid:always,issuer\n",
        encoding="ascii",
    )
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-days", "1", "-config", str(ca_cnf),
            "-keyout", str(ca_key), "-out", str(ca_cert),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=30,
    )

    leaf_cnf.write_text(
        "[req]\ndistinguished_name=dn\nprompt=no\n"
        f"[dn]\nCN={PROBE_HOST}\n"
        "[v3_ext]\nbasicConstraints=CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid,issuer\n"
        f"subjectAltName=DNS:{PROBE_HOST},IP:127.0.0.1\n",
        encoding="ascii",
    )
    subprocess.run(
        [
            "openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes",
            "-config", str(leaf_cnf),
            "-keyout", str(leaf_key), "-out", str(leaf_csr),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    subprocess.run(
        [
            "openssl", "x509", "-req", "-in", str(leaf_csr),
            "-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial",
            "-out", str(leaf_cert), "-days", "1",
            "-extensions", "v3_ext", "-extfile", str(leaf_cnf),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    ca_key.chmod(0o600)
    leaf_key.chmod(0o600)
    return ca_cert, leaf_cert, leaf_key


@contextmanager
def voice_route_probe_env(required, env, temp):
    if not any(selector.startswith(PREFIX) for selector in required):
        yield dict(env)
        return

    devices = json.loads(
        subprocess.check_output(["xcrun", "simctl", "list", "devices", "--json"])
    )
    matches = [
        (runtime, device)
        for runtime, rows in devices["devices"].items()
        for device in rows
        if device["udid"] == env["SIMULATOR_ID"]
    ]
    if len(matches) != 1:
        raise ValueError("Cannot identify the probe simulator runtime")
    runtime, source = matches[0]

    owned = None
    https_server = None
    ctrl_server = None
    previous = signal.getsignal(signal.SIGTERM)

    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    try:
        with tempfile.TemporaryDirectory(dir=temp, prefix="voice-route-probe-") as directory:
            root = Path(directory)
            ca_cert, leaf_cert, leaf_key = _generate_certs(root)

            owned = subprocess.check_output(
                [
                    "xcrun", "simctl", "create",
                    "Avibe Voice Route Probe",
                    source["deviceTypeIdentifier"],
                    runtime,
                ],
                text=True,
            ).strip()
            if not re.fullmatch(r"[0-9A-Fa-f-]{36}", owned):
                raise ValueError(f"Unexpected created simulator identifier: {owned!r}")

            try:
                subprocess.run(["xcrun", "simctl", "boot", owned], check=True, timeout=60)
                subprocess.run(["xcrun", "simctl", "bootstatus", owned, "-b"], check=True, timeout=180)
                subprocess.run(
                    ["xcrun", "simctl", "keychain", owned, "add-root-cert", str(ca_cert)],
                    check=True,
                    timeout=120,
                )

                state = _ProbeState()
                ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                ssl_ctx.load_cert_chain(certfile=str(leaf_cert), keyfile=str(leaf_key))

                https_server = _CountingTLSServer(
                    ("127.0.0.1", 0), _make_https_handler(state), ssl_ctx, state
                )
                tls_port = https_server.server_address[1]
                threading.Thread(target=https_server.serve_forever, daemon=True).start()

                ctrl_server = ThreadingHTTPServer(("127.0.0.1", 0), _make_ctrl_handler(state))
                ctrl_server.daemon_threads = True
                ctrl_port = ctrl_server.server_address[1]
                threading.Thread(target=ctrl_server.serve_forever, daemon=True).start()

                print(
                    f"[voice-route-probe-fixture] host={PROBE_HOST} tls_port={tls_port} ctrl_port={ctrl_port} sim={owned}",
                    flush=True,
                )
                yield {
                    **env,
                    "SIMULATOR_ID": owned,
                    "TEST_RUNNER_VOICE_ROUTE_PROBE_HOST": PROBE_HOST,
                    "TEST_RUNNER_VOICE_ROUTE_PROBE_TLS_PORT": str(tls_port),
                    "TEST_RUNNER_VOICE_ROUTE_PROBE_CTRL_PORT": str(ctrl_port),
                }
            finally:
                for srv in (https_server, ctrl_server):
                    if srv is not None:
                        try:
                            srv.shutdown()
                            srv.server_close()
                        except Exception as err:
                            print(f"Voice route probe server cleanup failed: {err}", file=sys.stderr, flush=True)
                for op in ("shutdown", "delete"):
                    try:
                        subprocess.run(["xcrun", "simctl", op, owned], check=True, timeout=60)
                    except Exception as err:
                        print(f"Voice route probe simulator {owned} {op} failed: {err}", file=sys.stderr, flush=True)
    finally:
        signal.signal(signal.SIGTERM, previous)
