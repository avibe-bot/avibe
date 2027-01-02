"""Two loopback TLS servers with different keys under one disposable root, for ServerTrustQuestionTests.

Modeled on ios/scripts/show_home_fixture.py: owns a disposable simulator, adds the disposable
root to it (`xcrun simctl keychain <udid> add-root-cert`), and runs server "expected" and server
"other" behind a loopback HTTP CONNECT proxy whose target a test can switch, plus a loopback
control endpoint that reports what each server received. Request bytes are counted after TLS,
before any parsing.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse

PREFIX = "AvibeTests/ServerTrustQuestionTests/"
HOME_HOST = "home.avibe-trust-trial.test"
CORS_HOST = "cors.avibe-trust-trial.test"
COOKIE_NAME = "__Host-trial"
COOKIE_SECRET = "trial-cookie-value"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def generate_pki(root: Path) -> dict[str, Path | str]:
    """One root and two leaf certificates with different keys under it."""
    ca_cnf = root / "ca.cnf"
    ca_key = root / "ca.key"
    ca_pem = root / "ca.pem"
    ca_cnf.write_text(
        "[req]\n"
        "distinguished_name=dn\n"
        "x509_extensions=v3_ca\n"
        "prompt=no\n"
        "[dn]\n"
        "CN=Avibe Trust Trial Root CA\n"
        "[v3_ca]\n"
        "basicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier=hash\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256",
            "-days", "2", "-config", str(ca_cnf), "-extensions", "v3_ca",
            "-keyout", str(ca_key), "-out", str(ca_pem),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30,
    )
    ca_key.chmod(0o600)

    leaf_ext = root / "leaf.ext"
    leaf_ext.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        f"subjectAltName=DNS:{HOME_HOST},DNS:{CORS_HOST},IP:127.0.0.1\n",
        encoding="utf-8",
    )

    out: dict[str, Path | str] = {"ca_pem": ca_pem}
    for label, serial in (("expected", "1001"), ("other", "1002")):
        key = root / f"{label}.key"
        csr = root / f"{label}.csr"
        leaf = root / f"{label}.pem"
        chain = root / f"{label}.chain.pem"
        der = root / f"{label}.der"
        subprocess.run(
            [
                "openssl", "req", "-newkey", "rsa:2048", "-nodes",
                "-subj", f"/CN=home-{label}.avibe-trust-trial.test",
                "-keyout", str(key), "-out", str(csr),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30,
        )
        key.chmod(0o600)
        subprocess.run(
            [
                "openssl", "x509", "-req", "-in", str(csr),
                "-CA", str(ca_pem), "-CAkey", str(ca_key),
                "-set_serial", serial, "-days", "2", "-sha256",
                "-extfile", str(leaf_ext), "-out", str(leaf),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30,
        )
        chain.write_text(leaf.read_text(encoding="utf-8") + ca_pem.read_text(encoding="utf-8"), encoding="utf-8")
        subprocess.run(
            ["openssl", "x509", "-in", str(leaf), "-outform", "DER", "-out", str(der)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30,
        )
        out[f"{label}_key"] = key
        out[f"{label}_chain"] = chain
        out[f"{label}_der_b64"] = base64.b64encode(der.read_bytes()).decode("ascii")
    return out


class ServerStats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.tls_accepts = 0
            self.tls_handshakes_completed = 0
            self.tls_handshake_errors = 0
            self.tls_sessions_reused = 0
            self.http_bytes_received = 0
            self.cookies_seen = 0
            self.requests: list[str] = []
            self.last_handshake_error = ""

    def record_accept(self) -> None:
        with self._lock:
            self.tls_accepts += 1

    def record_handshake_complete(self, reused: bool) -> None:
        with self._lock:
            self.tls_handshakes_completed += 1
            if reused:
                self.tls_sessions_reused += 1

    def record_handshake_error(self, message: str) -> None:
        with self._lock:
            self.tls_handshake_errors += 1
            self.last_handshake_error = message[:200]

    def record_raw_bytes(self, chunk: bytes) -> None:
        with self._lock:
            self.http_bytes_received += len(chunk)

    def record_request(self, request_line: str, has_secret: bool) -> None:
        with self._lock:
            self.requests.append(request_line[:200])
            if has_secret:
                self.cookies_seen += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "tls_accepts": self.tls_accepts,
                "tls_handshakes_completed": self.tls_handshakes_completed,
                "tls_handshake_errors": self.tls_handshake_errors,
                "tls_sessions_reused": self.tls_sessions_reused,
                "http_bytes_received": self.http_bytes_received,
                "cookies_seen": self.cookies_seen,
                "requests": list(self.requests),
                "last_handshake_error": self.last_handshake_error,
            }


class CountingTLSServer:
    """HTTP/1.1 + WebSocket TLS server that counts every decrypted byte before parsing."""

    def __init__(self, label: str, chain_pem: Path, key_pem: Path) -> None:
        self.label = label
        self.stats = ServerStats()
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.load_cert_chain(certfile=str(chain_pem), keyfile=str(key_pem))
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(64)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(client,), daemon=True).start()

    def _handle_conn(self, raw_sock: socket.socket) -> None:
        self.stats.record_accept()
        raw_sock.settimeout(8.0)
        conn: ssl.SSLSocket | None = None
        try:
            conn = self.ctx.wrap_socket(raw_sock, server_side=True)
        except Exception as exc:
            self.stats.record_handshake_error(f"{type(exc).__name__}: {exc}")
            try:
                raw_sock.close()
            except OSError:
                pass
            return

        reused = bool(getattr(conn, "session_reused", False))
        self.stats.record_handshake_complete(reused=reused)
        buf = bytearray()
        try:
            while not self._stop.is_set():
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    self.stats.record_raw_bytes(chunk)
                    buf.extend(chunk)
                head_end = buf.index(b"\r\n\r\n")
                head_bytes = bytes(buf[:head_end])
                del buf[: head_end + 4]

                lines = head_bytes.decode("iso-8859-1", errors="replace").split("\r\n")
                request_line = lines[0] if lines else ""
                parts = request_line.split(" ")
                method = parts[0] if len(parts) >= 1 else "GET"
                path = parts[1] if len(parts) >= 2 else "/"
                headers: dict[str, str] = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

                content_length = int(headers.get("content-length", "0") or "0")
                body_buf = bytearray()
                if content_length > 0:
                    take = min(content_length, len(buf))
                    body_buf.extend(buf[:take])
                    del buf[:take]
                    while len(body_buf) < content_length:
                        chunk = conn.recv(min(65536, content_length - len(body_buf)))
                        if not chunk:
                            break
                        self.stats.record_raw_bytes(chunk)
                        body_buf.extend(chunk)

                has_secret = (
                    COOKIE_SECRET.encode("ascii") in head_bytes
                    or COOKIE_SECRET.encode("ascii") in body_buf
                )
                self.stats.record_request(f"{method} {path}", has_secret=has_secret)

                if headers.get("upgrade", "").lower() == "websocket":
                    ws_key = headers.get("sec-websocket-key", "")
                    accept = base64.b64encode(
                        hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
                    ).decode("ascii")
                    conn.sendall(
                        (
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                        ).encode("ascii")
                    )
                    try:
                        conn.settimeout(2.0)
                        conn.recv(1024)
                    except OSError:
                        pass
                    return

                response = self._build_response(method, path)
                conn.sendall(response)
                if headers.get("connection", "").lower() == "close":
                    return
        except OSError:
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

    def _build_response(self, method: str, path: str) -> bytes:
        cors = (
            f"Access-Control-Allow-Origin: https://{HOME_HOST}\r\n"
            "Access-Control-Allow-Credentials: true\r\n"
            "Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
            "Access-Control-Allow-Headers: X-Trial-Preflight, Content-Type, Authorization\r\n"
        )
        if method == "OPTIONS":
            return (
                "HTTP/1.1 204 No Content\r\n"
                + cors
                + "Content-Length: 0\r\nConnection: keep-alive\r\n\r\n"
            ).encode("ascii")
        if path == "/api/csrf-token":
            body = b'{"csrf_token":"trial-csrf"}'
            return (
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + cors
                + f"Cache-Control: no-store\r\nContent-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n"
            ).encode("ascii") + body
        if path.startswith("/download"):
            body = f"download-from-{self.label}".encode("utf-8")
            return (
                "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n"
                'Content-Disposition: attachment; filename="trial.txt"\r\n'
                + cors
                + f"Cache-Control: no-store\r\nContent-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n"
            ).encode("ascii") + body
        if path in ("/", "/seed", "/child"):
            body = f"<!doctype html><title>{self.label}:{path}</title><p>{self.label}</p>".encode("utf-8")
            cookie = f"Set-Cookie: {COOKIE_NAME}={COOKIE_SECRET}; Path=/; Secure; HttpOnly\r\n"
            return (
                "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                + cookie
                + cors
                + f"Cache-Control: no-store\r\nContent-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n"
            ).encode("ascii") + body
        body = json.dumps({"server": self.label, "path": path}).encode("utf-8")
        return (
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + cors
            + f"Cache-Control: no-store\r\nContent-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n"
        ).encode("ascii") + body


class SwitchableConnectProxy:
    """HTTP CONNECT proxy that pipes raw bytes to one of the two servers."""

    def __init__(self, true_port: int, false_port: int) -> None:
        self._ports = {"expected": true_port, "other": false_port}
        self._lock = threading.Lock()
        self._routes = {HOME_HOST: "expected", CORS_HOST: "other"}
        self._connects = 0
        self._active: list[tuple[socket.socket, socket.socket]] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(64)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.drop_tunnels()
        try:
            self._sock.close()
        except OSError:
            pass

    def set_route(self, host: str, target: str, drop_tunnels: bool) -> None:
        if target not in self._ports:
            raise ValueError(f"Unknown route target: {target}")
        with self._lock:
            self._routes[host.lower()] = target
        if drop_tunnels:
            self.drop_tunnels()

    def drop_tunnels(self) -> None:
        with self._lock:
            pairs = list(self._active)
            self._active.clear()
        for a, b in pairs:
            for sock in (a, b):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass

    def reset_counters(self, drop_tunnels: bool = False) -> None:
        with self._lock:
            self._connects = 0
        if drop_tunnels:
            self.drop_tunnels()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "connects": self._connects,
                "routes": dict(self._routes),
                "active_tunnels": len(self._active),
            }

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_connect, args=(client,), daemon=True).start()

    def _handle_connect(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(5.0)
            buf = bytearray()
            while b"\r\n\r\n" not in buf and len(buf) < 8192:
                chunk = client.recv(4096)
                if not chunk:
                    return
                buf.extend(chunk)
            if b"\r\n\r\n" not in buf:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return
            head_end = buf.index(b"\r\n\r\n")
            head = bytes(buf[:head_end]).decode("iso-8859-1", errors="replace")
            early = bytes(buf[head_end + 4 :])
            first_line = head.split("\r\n", 1)[0].split(" ")
            if len(first_line) < 2 or first_line[0] != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return
            host = first_line[1].split(":", 1)[0].lower()
            with self._lock:
                target = self._routes.get(host)
                if target is not None:
                    self._connects += 1
            if target is None:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            upstream = socket.create_connection(("127.0.0.1", self._ports[target]), timeout=5.0)
            client.settimeout(None)
            upstream.settimeout(None)
            with self._lock:
                self._active.append((client, upstream))
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if early:
                upstream.sendall(early)

            def pump(src: socket.socket, dst: socket.socket) -> None:
                try:
                    while True:
                        data = src.recv(65536)
                        if not data:
                            try:
                                dst.shutdown(socket.SHUT_WR)
                            except OSError:
                                pass
                            return
                        dst.sendall(data)
                except OSError:
                    return

            t1 = threading.Thread(target=pump, args=(client, upstream), daemon=True)
            t2 = threading.Thread(target=pump, args=(upstream, client), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        except OSError:
            return
        finally:
            with self._lock:
                if upstream is not None:
                    self._active = [p for p in self._active if p != (client, upstream)]
            for sock in (client, upstream):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass


def serve_fixture(work_dir: Path, report_file: Path) -> None:
    pki = generate_pki(work_dir)
    true_server = CountingTLSServer("expected", Path(pki["expected_chain"]), Path(pki["expected_key"]))
    false_server = CountingTLSServer("other", Path(pki["other_chain"]), Path(pki["other_key"]))
    true_server.start()
    false_server.start()
    proxy = SwitchableConnectProxy(true_server.port, false_server.port)
    proxy.start()

    class ControlHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/stats":
                self._send_json(
                    200,
                    {
                        "expected": true_server.stats.snapshot(),
                        "other": false_server.stats.snapshot(),
                        "proxy": proxy.snapshot(),
                    },
                )
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/reset":
                drop = qs.get("drop_tunnels", ["0"])[0] == "1"
                true_server.stats.reset()
                false_server.stats.reset()
                proxy.reset_counters(drop_tunnels=drop)
                self._send_json(200, {"ok": True})
                return
            if parsed.path == "/route":
                host = qs.get("host", [HOME_HOST])[0]
                target = qs.get("target", ["expected"])[0]
                drop = qs.get("drop_tunnels", ["0"])[0] == "1"
                proxy.set_route(host, target, drop_tunnels=drop)
                self._send_json(200, {"ok": True, "routes": proxy.snapshot()["routes"]})
                return
            self._send_json(404, {"error": "not_found"})

    control = ThreadingHTTPServer(("127.0.0.1", 0), ControlHandler)
    control_port = control.server_address[1]
    report = {
        "pid": os.getpid(),
        "ca_pem": str(pki["ca_pem"]),
        "control_url": f"http://127.0.0.1:{control_port}",
        "proxy_port": proxy.port,
        "expected_port": true_server.port,
        "other_port": false_server.port,
        "expected_cert_der_b64": str(pki["expected_der_b64"]),
    }
    tmp_report = report_file.with_suffix(".tmp")
    tmp_report.write_text(json.dumps(report), encoding="utf-8")
    tmp_report.replace(report_file)

    def _stop(_signum, _frame):
        threading.Thread(target=control.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        control.serve_forever(poll_interval=0.2)
    finally:
        proxy.stop()
        true_server.stop()
        false_server.stop()
        control.server_close()


def _stop_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


@contextmanager
def trust_trial_env(required, env, temp):
    """Own a disposable simulator that trusts the disposable root, and run the two servers."""
    if not any(selector.startswith(PREFIX) for selector in required):
        yield dict(env)
        return
    devices = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "devices", "--json"]))
    matches = [
        (runtime, device)
        for runtime, rows in devices["devices"].items()
        for device in rows
        if device["udid"] == env["SIMULATOR_ID"]
    ]
    if len(matches) != 1:
        raise ValueError("Cannot identify the fixture simulator runtime")
    runtime, source = matches[0]
    # A fixture before this one may already own a disposable simulator (it replaced the
    # job's SIMULATOR_ID): then only this root is added to it, and it stays that fixture's.
    borrowed = env["SIMULATOR_ID"] != os.environ.get("SIMULATOR_ID")
    owned = None
    proc = None
    previous = signal.getsignal(signal.SIGTERM)

    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    try:
        with tempfile.TemporaryDirectory(dir=temp, prefix="trust-trial-") as directory:
            root = Path(directory)
            ready = root / "ready.json"
            proc = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).resolve()), "--serve", str(root), "--report", str(ready)]
            )
            deadline = time.monotonic() + 30
            report = None
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    report = json.loads(ready.read_text(encoding="utf-8"))
                except (FileNotFoundError, json.JSONDecodeError):
                    time.sleep(0.1)
                    continue
                if report.get("pid") == proc.pid:
                    break
                report = None
            if report is None:
                raise RuntimeError("Server-trust fixture did not become ready")

            try:
                if borrowed:
                    owned = env["SIMULATOR_ID"]
                else:
                    owned = subprocess.check_output(
                        ["xcrun", "simctl", "create", f"Avibe Trust Question CI {os.getpid()}", source["deviceTypeIdentifier"], runtime],
                        text=True,
                    ).strip()
                if not re.fullmatch(r"[0-9A-Fa-f-]{36}", owned):
                    raise ValueError(f"Unexpected created simulator identifier: {owned!r}")
            except BaseException:
                _stop_proc(proc)
                raise
            try:
                if not borrowed:
                    subprocess.run(["xcrun", "simctl", "boot", owned], check=True, timeout=60)
                # A second simulator beside the gate's own boots slowly on a busy runner: the gate's own bound.
                subprocess.run(["xcrun", "simctl", "bootstatus", owned, "-b"], check=True, timeout=600)
                for attempt in range(3):
                    try:
                        subprocess.run(
                            ["xcrun", "simctl", "keychain", owned, "add-root-cert", report["ca_pem"]],
                            check=True,
                            timeout=180,
                        )
                        break
                    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                        if attempt == 2:
                            raise
                        time.sleep(15)
                yield {
                    **env,
                    "SIMULATOR_ID": owned,
                    "TEST_RUNNER_AVIBE_TRUST_TRIAL_CONTROL_URL": report["control_url"],
                    "TEST_RUNNER_AVIBE_TRUST_TRIAL_PROXY_PORT": str(report["proxy_port"]),
                    "TEST_RUNNER_AVIBE_TRUST_TRIAL_EXPECTED_PORT": str(report["expected_port"]),
                    "TEST_RUNNER_AVIBE_TRUST_TRIAL_OTHER_PORT": str(report["other_port"]),
                    "TEST_RUNNER_AVIBE_TRUST_TRIAL_EXPECTED_CERT_DER_B64": report["expected_cert_der_b64"],
                }
            finally:
                if proc is not None:
                    _stop_proc(proc)
                for op in ("shutdown", "delete"):
                    if not borrowed:
                        subprocess.run(["xcrun", "simctl", op, owned], check=False, timeout=60)
    finally:
        signal.signal(signal.SIGTERM, previous)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--run-only", action="store_true")
    parser.add_argument("--products", type=Path)
    parser.add_argument("--xcresult", type=Path)
    parser.add_argument("--log", type=Path)
    args = parser.parse_args()
    if args.serve and args.report:
        serve_fixture(args.serve, args.report)
        return 0
    if args.run_only:
        from ios.scripts import pr_xctest_shards as transport
        from ios.scripts import xctest_support as native

        temp = Path(os.environ["RUNNER_TEMP"])
        runfile = transport.runfile(args.products, "AvibeTests")
        selector = "AvibeTests/ServerTrustQuestionTests"
        with trust_trial_env([PREFIX + "test01"], os.environ, temp) as env:
            cmd = [
                "xcodebuild", "-xctestrun", str(args.products / runfile),
                "-destination", f"platform=iOS Simulator,id={env['SIMULATOR_ID']}",
                "-parallel-testing-enabled", "NO",
                "-resultBundlePath", str(args.xcresult),
                f"-only-testing:{selector}",
                "test-without-building",
            ]
            proc = native.run_logged(cmd, env, args.log)
            return proc.returncode
    parser.error("Specify --serve DIR --report FILE or --run-only")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
