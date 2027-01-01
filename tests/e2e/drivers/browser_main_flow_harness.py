"""Isolated loopback hosted-mode harness for real browser main-flow smokes.

Starts real ``main.py`` (Controller + ClaudeAgent) and real ``vibe.ui_server``
(serving built ``ui/dist``) behind an ephemeral loopback TLS reverse proxy and
a loopback RS256 OIDC IdP, using a deterministic local fake-claude CLI script
at the external model boundary.

Design guarantees:
- Zero external accounts, credentials, models, or network egress.
- Every child process loads ``loopback_guard_site/sitecustomize.py`` which
  blocks and logs any non-loopback socket/DNS attempt; the audit must be zero.
- No product routes (``/auth/*``, ``/api/*``, ``/api/events``) are stubbed.
- Supports two completely independent instances on distinct local hostnames
  (for example ``inst-a.localhost`` and ``inst-b.localhost``) with separate
  ``AVIBE_HOME``, SQLite state, ``session_secret``, and ``instance_id``.
- Cleans up only processes it spawned, by recorded PID.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import datetime
import hashlib
import ipaddress
import json
import os
import secrets
import select
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from contextlib import suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests.fixtures.device_test_helpers import (  # noqa: E402
    reap_child,
    register_owned_process,
    unregister_owned_process,
)

LOOPBACK_GUARD_SITE = Path(__file__).resolve().parent / "loopback_guard_site"

_SAFE_ENV_KEYS = ("LANG", "LC_ALL", "LC_CTYPE", "TZ", "PATH")

_FAKE_CLAUDE_SCRIPT = '''#!{python}
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

STATE_DIR = Path(os.environ["AVIBE_FAKE_CLAUDE_STATE_DIR"])
MODE_FILE = STATE_DIR / "mode.json"
TURNS_FILE = STATE_DIR / "turns.json"


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\\n")
    sys.stdout.flush()


def _read_mode() -> str:
    try:
        data = json.loads(MODE_FILE.read_text(encoding="utf-8"))
        mode = str(data.get("mode", "reply")).strip().lower()
        return mode if mode in ("reply", "error") else "reply"
    except Exception:
        return "reply"


def _next_turn_seq() -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    seq = 0
    try:
        seq = int(json.loads(TURNS_FILE.read_text(encoding="utf-8")).get("seq", 0))
    except Exception:
        seq = 0
    seq += 1
    TURNS_FILE.write_text(json.dumps({{"seq": seq}}), encoding="utf-8")
    return seq


def _extract_user_text(message: dict) -> str:
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "\\n".join(parts)
    return str(content)


def _say(words: str) -> str:
    """As a real Claude speaks: with the command, from its own shell. What is left for the final message is an empty closing slip."""
    sent = subprocess.run(
        [sys.executable, "-m", "vibe", "send", os.environ["AVIBE_SESSION_ID"]],
        input=words, capture_output=True, text=True, timeout=60, check=False,
    )
    (STATE_DIR / "send.log").write_text(f"{{sent.returncode}}\\n{{sent.stdout}}\\n{{sent.stderr}}", encoding="utf-8")
    return "{{}}"


def main() -> int:
    if "--version" in sys.argv or "-v" in sys.argv:
        print("2.1.100 (Claude Code)")
        return 0

    session_id = f"fake-claude-{{uuid.uuid4().hex[:12]}}"
    initialized = False

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(frame, dict):
            continue

        msg_type = frame.get("type")
        if msg_type == "control_request":
            req_id = str(frame.get("request_id", ""))
            req = frame.get("request") if isinstance(frame.get("request"), dict) else {{}}
            subtype = str(req.get("subtype", ""))
            _emit({{
                "type": "control_response",
                "response": {{
                    "subtype": "success",
                    "request_id": req_id,
                    "response": {{
                        "commands": [],
                        "output_style": "default",
                        "available_output_styles": ["default"],
                    }},
                }},
            }})
            if subtype == "initialize" and not initialized:
                initialized = True
                _emit({{
                    "type": "system",
                    "subtype": "init",
                    "session_id": session_id,
                    "cwd": os.getcwd(),
                    "model": "claude-smoke",
                    "tools": [],
                }})
            continue

        if msg_type == "user":
            if not initialized:
                initialized = True
                _emit({{
                    "type": "system",
                    "subtype": "init",
                    "session_id": session_id,
                    "cwd": os.getcwd(),
                    "model": "claude-smoke",
                    "tools": [],
                }})
            message = frame.get("message") if isinstance(frame.get("message"), dict) else {{}}
            user_text = _extract_user_text(message)
            mode = _read_mode()
            if mode == "error":
                _emit({{
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": True,
                    "duration_ms": 5,
                    "duration_api_ms": 5,
                    "num_turns": 1,
                    "session_id": session_id,
                    "result": "SMOKE_CONTROLLED_AGENT_ERROR",
                    "uuid": f"res-{{uuid.uuid4().hex[:12]}}",
                }})
                continue

            seq = _next_turn_seq()
            probe_match = re.search(r"SMOKE_PROBE_[A-Za-z0-9_:-]+", user_text)
            digest_input = probe_match.group(0) if probe_match else user_text.strip()
            digest = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()[:8]
            final_text = _say(f"SMOKE_AGENT_REPLY::turn-{{seq}}::{{digest}}")
            _emit({{
                "type": "assistant",
                "message": {{
                    "id": f"msg_{{uuid.uuid4().hex[:12]}}",
                    "role": "assistant",
                    "model": "claude-smoke",
                    "content": [{{"type": "text", "text": final_text}}],
                }},
                "session_id": session_id,
                "uuid": f"ast-{{uuid.uuid4().hex[:12]}}",
            }})
            _emit({{
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "duration_ms": 5,
                "duration_api_ms": 5,
                "num_turns": 1,
                "session_id": session_id,
                "result": final_text,
                "uuid": f"res-{{uuid.uuid4().hex[:12]}}",
            }})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _b64url_uint(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8 or 1, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _authority(host: str, port: int) -> str:
    """How a browser names it. An Avibe's own name stands for port 443: there the browser is told where to find it
    (``--host-resolver-rules``), as some things exist only under such a name."""
    return host if host.endswith(".avibe.bot") else f"{host}:{port}"


def _generate_loopback_tls_cert(target_dir: Path, hostnames: tuple[str, ...]) -> tuple[Path, Path]:
    """Create an ephemeral self-signed SAN certificate for loopback hostnames."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostnames[0])])
    sans: list[x509.GeneralName] = [
        x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
        x509.IPAddress(ipaddress.IPv6Address("::1")),
    ]
    seen_dns: set[str] = set()
    for name in ("localhost", "inst-a.localhost", "inst-b.localhost", *hostnames):
        cleaned = name.strip().lower()
        if not cleaned or cleaned in seen_dns:
            continue
        try:
            ipaddress.ip_address(cleaned)
            continue
        except ValueError:
            seen_dns.add(cleaned)
            sans.append(x509.DNSName(cleaned))

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = target_dir / "loopback-cert.pem"
    key_path = target_dir / "loopback-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    os.chmod(key_path, 0o600)
    return cert_path, key_path


@dataclass
class OIDCClientSpec:
    client_id: str
    instance_id: str
    public_host: str
    tls_port: int
    subject: str
    email: str
    role: str = "owner"
    access_source: str = "owner"
    instance_kind: str = "personal"


class LoopbackOIDCProvider:
    """Minimal loopback-only RS256 OIDC IdP with real PKCE S256 validation."""

    def __init__(self) -> None:
        self._private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self._private_pem = self._private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        pub_numbers = self._private_key.public_key().public_numbers()
        self._kid = "smoke-rsa-1"
        self._jwks = {
            "keys": [
                {
                    "kty": "RSA",
                    "use": "sig",
                    "alg": "RS256",
                    "kid": self._kid,
                    "n": _b64url_uint(pub_numbers.n),
                    "e": _b64url_uint(pub_numbers.e),
                }
            ]
        }
        self._lock = threading.Lock()
        self._clients: dict[str, OIDCClientSpec] = {}
        self._codes: dict[str, dict[str, Any]] = {}
        self._mode = "normal"
        self._consent_ui = False
        self.owner_passkeys: list[dict[str, Any]] = []
        self._authorize_count = 0
        self._token_exchange_count = 0
        self._token_exchange_succeeded_count = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def issuer(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stats(self) -> dict[str, int]:
        """Sanitized integer counters only (never exposes codes, tokens, or secrets)."""
        with self._lock:
            return {
                "authorize_count": self._authorize_count,
                "token_exchange_count": self._token_exchange_count,
                "token_exchange_succeeded_count": self._token_exchange_succeeded_count,
            }

    def register_client(self, spec: OIDCClientSpec) -> None:
        with self._lock:
            self._clients[spec.client_id] = spec

    def set_mode(self, mode: str, *, consent_ui: bool | None = None) -> None:
        if mode not in ("normal", "wrong_nonce", "wrong_instance", "reject_token"):
            raise ValueError(f"unsupported IdP mode: {mode!r}")
        with self._lock:
            self._mode = mode
            if consent_ui is not None:
                self._consent_ui = bool(consent_ui)

    def start(self) -> None:
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/fixtures/models-dev.json":
                    self._send_json(200, {})
                    return
                if parsed.path == "/fixtures/backend-models.json":
                    catalog_path = REPO_ROOT / "vibe" / "data" / "backend_models.json"
                    data = json.loads(catalog_path.read_text(encoding="utf-8")) if catalog_path.exists() else {}
                    self._send_json(200, data)
                    return
                if parsed.path == "/fixtures/pypi-avibe-os.json":
                    self._send_json(200, {"info": {"version": "0.0.0.dev0"}, "releases": {}})
                    return
                if parsed.path == "/fixtures/releases.json":
                    self._send_json(200, {"schema_version": 1, "repository": "avibe-bot/avibe", "releases": []})
                    return
                if parsed.path.startswith("/api/v1/instances/"):
                    if parsed.path.endswith("/authorization-revision"):
                        self._send_json(200, {"authorization_revision": 1})
                        return
                    if parsed.path.endswith("/owner-passkeys"):
                        instance = parsed.path.split("/")[4]
                        owner = next(each.subject for each in provider._clients.values() if each.instance_id == instance)
                        self._send_json(200, {"owner_subject": owner, "passkeys": provider.owner_passkeys})
                        return
                    self._send_json(200, {"ok": True})
                    return
                if parsed.path == "/oauth/jwks":
                    self._send_json(200, provider._jwks)
                    return
                if parsed.path == "/oauth/authorize":
                    params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                    client_id = (params.get("client_id") or [""])[0]
                    redirect_uri = (params.get("redirect_uri") or [""])[0]
                    response_type = (params.get("response_type") or [""])[0]
                    state = (params.get("state") or [""])[0]
                    nonce = (params.get("nonce") or [""])[0]
                    code_challenge = (params.get("code_challenge") or [""])[0]
                    challenge_method = (params.get("code_challenge_method") or [""])[0]

                    with provider._lock:
                        client = provider._clients.get(client_id)
                    if client is None:
                        self._send_json(400, {"error": "invalid_client"})
                        return
                    expected_redirect = f"https://{client.public_host}/auth/callback"
                    if (
                        response_type != "code"
                        or redirect_uri != expected_redirect
                        or challenge_method != "S256"
                        or not code_challenge
                        or not state
                        or not nonce
                    ):
                        self._send_json(400, {"error": "invalid_request"})
                        return

                    code = secrets.token_urlsafe(24)
                    with provider._lock:
                        provider._authorize_count += 1
                        provider._codes[code] = {
                            "client_id": client_id,
                            "redirect_uri": redirect_uri,
                            "code_challenge": code_challenge,
                            "nonce": nonce,
                            "used": False,
                            "created_at": time.time(),
                        }
                    callback_url = (
                        f"https://{_authority(client.public_host, client.tls_port)}/auth/callback"
                        f"?{urllib.parse.urlencode({'code': code, 'state': state})}"
                    )
                    with provider._lock:
                        consent_ui = provider._consent_ui
                    if consent_ui:
                        escaped_href = callback_url.replace("&", "&amp;").replace('"', "&quot;")
                        html = (
                            "<!doctype html><meta charset='utf-8'><title>Synthetic Smoke IdP</title>"
                            "<main><h1>Synthetic Smoke IdP</h1>"
                            f"<p data-smoke-idp-instance='{client.instance_id}'>{client.email}</p>"
                            f"<a id='approve-login' href=\"{escaped_href}\">Sign in</a>"
                            "</main>"
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(html)))
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(html)
                        return
                    self.send_response(302)
                    self.send_header("Location", callback_url)
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path.startswith("/api/v1/instances/"):
                    length = int(self.headers.get("Content-Length") or "0")
                    if length > 0:
                        self.rfile.read(length)
                    self._send_json(200, {"ok": True})
                    return
                if parsed.path != "/oauth/token":
                    self._send_json(404, {"error": "not_found"})
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                form = urllib.parse.parse_qs(raw, keep_blank_values=True)
                grant_type = (form.get("grant_type") or [""])[0]
                client_id = (form.get("client_id") or [""])[0]
                redirect_uri = (form.get("redirect_uri") or [""])[0]
                code = (form.get("code") or [""])[0]
                code_verifier = (form.get("code_verifier") or [""])[0]

                with provider._lock:
                    provider._token_exchange_count += 1
                    mode = provider._mode
                    client = provider._clients.get(client_id)
                    record = provider._codes.get(code)
                    if mode == "reject_token":
                        self._send_json(400, {"error": "invalid_grant", "detail": "controlled_rejection"})
                        return
                    if (
                        grant_type != "authorization_code"
                        or client is None
                        or record is None
                        or record["used"]
                        or record["client_id"] != client_id
                        or record["redirect_uri"] != redirect_uri
                    ):
                        self._send_json(400, {"error": "invalid_grant"})
                        return
                    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
                    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
                    if computed != record["code_challenge"]:
                        self._send_json(400, {"error": "invalid_grant", "detail": "pkce_mismatch"})
                        return
                    record["used"] = True
                    provider._token_exchange_succeeded_count += 1
                    bound_nonce = record["nonce"]

                now = int(time.time())
                claims = {
                    "iss": provider.issuer,
                    "aud": client.client_id,
                    "sub": client.subject,
                    "email": client.email,
                    "email_verified": True,
                    "nonce": "wrong-nonce-negative-control" if mode == "wrong_nonce" else bound_nonce,
                    "iat": now,
                    "exp": now + 600,
                    "vibe_instance_id": (
                        "inst-wrong-negative-control" if mode == "wrong_instance" else client.instance_id
                    ),
                    "vibe_instance_role": client.role,
                    "vibe_instance_access_source": client.access_source,
                    "vibe_instance_kind": client.instance_kind,
                    "vibe_instance_authorization_revision": 1,
                }
                id_token = jwt.encode(
                    claims,
                    provider._private_pem,
                    algorithm="RS256",
                    headers={"kid": provider._kid},
                )
                self._send_json(
                    200,
                    {
                        "id_token": id_token,
                        "token_type": "Bearer",
                        "expires_in": 600,
                    },
                )

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="smoke-oidc-idp",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None


class LoopbackTLSProxy:
    """Asyncio HTTPS reverse proxy supporting HTTP/1.1, SSE, and WebSocket upgrades."""

    def __init__(
        self,
        *,
        public_host: str,
        upstream_port: int,
        cert_path: Path,
        key_path: Path,
        bind_ipv6_localhost: bool = False,
    ) -> None:
        self.public_host = public_host
        self.upstream_port = upstream_port
        self.cert_path = cert_path
        self.key_path = key_path
        self.bind_ipv6_localhost = bind_ipv6_localhost
        self.port = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._servers: list[asyncio.AbstractServer] = []
        self._ready = threading.Event()
        self._start_error: BaseException | None = None
        self._active_event_streams: dict[int, tuple[asyncio.StreamWriter, asyncio.StreamWriter]] = {}
        self._total_event_streams_opened = 0
        self._total_event_streams_closed = 0
        self._probe_dir = os.environ.get("AVIBE_SMOKE_NETWORK_PROBE")
        self._probe_rows: list[dict[str, Any]] = []

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"smoke-tls-proxy-{self.public_host}",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(timeout=10):
            raise RuntimeError("LoopbackTLSProxy failed to start within 10s")
        if self._start_error is not None:
            raise self._start_error

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._start_servers())
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
            loop.close()
            return
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            with suppress(Exception):
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    async def _start_servers(self) -> None:
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(str(self.cert_path), str(self.key_path))
        srv_v4 = await asyncio.start_server(
            self._handle_client,
            host="127.0.0.1",
            port=0,
            ssl=ssl_ctx,
        )
        self._servers.append(srv_v4)
        self.port = int(srv_v4.sockets[0].getsockname()[1])
        if self.bind_ipv6_localhost:
            with suppress(OSError):
                srv_v6 = await asyncio.start_server(
                    self._handle_client,
                    host="::1",
                    port=self.port,
                    ssl=ssl_ctx,
                )
                self._servers.append(srv_v6)

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        stream_id: int | None = None
        probe = None
        if self._probe_dir:
            peer = client_writer.get_extra_info("peername")
            probe = {"peer": peer[1] if peer else None, "tls_ms": time.time_ns() // 1_000_000}
            self._probe_rows.append(probe)
        try:
            raw_head = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), timeout=15)
            head_text = raw_head[:-4].decode("latin-1")
            lines = head_text.split("\r\n")
            if not lines or len(lines[0].split(" ")) < 3:
                return
            request_line = lines[0]
            _method, target, _version = request_line.split(" ", 2)
            path = urllib.parse.urlsplit(target).path
            if probe is not None:
                from tests.e2e.drivers.main_flow_netlog import route

                probe.update(route=route(path), request_ms=time.time_ns() // 1_000_000)

            is_upgrade = False
            is_chunked = False
            content_length = 0
            filtered_headers: list[tuple[str, str]] = []
            for header_line in lines[1:]:
                if ":" not in header_line:
                    continue
                name, value = header_line.split(":", 1)
                low = name.strip().lower()
                val = value.strip()
                if low in ("x-forwarded-host", "x-forwarded-proto", "x-forwarded-for", "proxy-connection"):
                    continue
                if low == "upgrade" and val.lower() == "websocket":
                    is_upgrade = True
                if low == "transfer-encoding" and "chunked" in val.lower():
                    is_chunked = True
                if low == "content-length":
                    with suppress(ValueError):
                        content_length = int(val)
                if low == "connection":
                    if "upgrade" in val.lower():
                        is_upgrade = True
                        filtered_headers.append((name.strip(), val))
                    continue
                filtered_headers.append((name.strip(), val))

            is_event_stream = is_upgrade or path == "/api/events" or path.startswith("/api/events?")
            if not is_upgrade:
                filtered_headers.append(("Connection", "close"))
            filtered_headers.append(("X-Forwarded-Host", _authority(self.public_host, self.port)))
            filtered_headers.append(("X-Forwarded-Proto", "https"))
            filtered_headers.append(("X-Forwarded-For", "127.0.0.1"))

            upstream_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", self.upstream_port)
            rebuilt = request_line + "\r\n" + "\r\n".join(f"{k}: {v}" for k, v in filtered_headers) + "\r\n\r\n"
            upstream_writer.write(rebuilt.encode("latin-1"))
            await upstream_writer.drain()

            if is_event_stream:
                self._total_event_streams_opened += 1
                stream_id = self._total_event_streams_opened
                self._active_event_streams[stream_id] = (client_writer, upstream_writer)

                async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                    try:
                        while True:
                            chunk = await src.read(65536)
                            if not chunk:
                                break
                            dst.write(chunk)
                            await dst.drain()
                    except (OSError, asyncio.CancelledError):
                        pass
                    finally:
                        with suppress(OSError):
                            if dst.can_write_eof():
                                dst.write_eof()

                t1 = asyncio.create_task(_pipe(client_reader, upstream_writer))
                t2 = asyncio.create_task(_pipe(upstream_reader, client_writer))
                done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                with suppress(Exception):
                    await asyncio.gather(*done, *pending, return_exceptions=True)
                return

            if is_chunked:
                while True:
                    size_line = await asyncio.wait_for(client_reader.readline(), timeout=15)
                    if not size_line:
                        break
                    upstream_writer.write(size_line)
                    chunk_size = int(size_line.split(b";", 1)[0].strip(), 16)
                    if chunk_size == 0:
                        while True:
                            trailer = await asyncio.wait_for(client_reader.readline(), timeout=15)
                            upstream_writer.write(trailer)
                            if trailer in (b"\r\n", b"\n", b""):
                                break
                        await upstream_writer.drain()
                        break
                    data = await asyncio.wait_for(client_reader.readexactly(chunk_size + 2), timeout=15)
                    upstream_writer.write(data)
                    await upstream_writer.drain()
            elif content_length > 0:
                remaining = content_length
                while remaining > 0:
                    chunk = await asyncio.wait_for(client_reader.read(min(65536, remaining)), timeout=15)
                    if not chunk:
                        break
                    upstream_writer.write(chunk)
                    await upstream_writer.drain()
                    remaining -= len(chunk)

            # Observe the ordinary response without introducing another read or
            # changing how bytes are relayed. Never put raw headers in a row.
            head = bytearray()
            while True:
                chunk = await upstream_reader.read(65536)
                if not chunk:
                    if probe is not None:
                        probe["upstream_eof_ms"] = time.time_ns() // 1_000_000
                    break
                client_writer.write(chunk)
                if probe is not None and "status" not in probe and len(head) < 65536:
                    head.extend(chunk[:65536 - len(head)])
                    if b"\r\n\r\n" in head:
                        from tests.e2e.drivers.main_flow_netlog import response_fields

                        lines = head.partition(b"\r\n\r\n")[0].decode("latin-1").split("\r\n")
                        probe.update(response_fields(lines), headers_ms=time.time_ns() // 1_000_000)
                        head.clear()
                await client_writer.drain()
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.CancelledError) as exc:
            if probe is not None:
                probe["exception"] = type(exc).__name__
        finally:
            if probe is not None:
                probe["close_called_ms"] = time.time_ns() // 1_000_000
            if stream_id is not None:
                self._active_event_streams.pop(stream_id, None)
                self._total_event_streams_closed += 1
            for writer in (upstream_writer, client_writer):
                if writer is not None:
                    with suppress(Exception):
                        writer.close()

    def drop_event_streams(self) -> int:
        """Forcibly close every active /api/events WebSocket or SSE connection."""
        if self._loop is None:
            return 0

        async def _drop() -> int:
            items = list(self._active_event_streams.items())
            for sid, (client_w, upstream_w) in items:
                self._active_event_streams.pop(sid, None)
                for writer in (client_w, upstream_w):
                    with suppress(Exception):
                        transport = writer.transport
                        if transport is not None:
                            transport.abort()
                        writer.close()
            return len(items)

        return int(asyncio.run_coroutine_threadsafe(_drop(), self._loop).result(timeout=5))

    def event_stream_stats(self) -> dict[str, Any]:
        if self._loop is None:
            return {"active": 0, "active_stream_ids": [], "total_opened": 0, "total_closed": 0}

        async def _stats() -> dict[str, Any]:
            return {
                "active": len(self._active_event_streams),
                "active_stream_ids": sorted(self._active_event_streams.keys()),
                "total_opened": self._total_event_streams_opened,
                "total_closed": self._total_event_streams_closed,
            }

        return asyncio.run_coroutine_threadsafe(_stats(), self._loop).result(timeout=5)

    def stop(self) -> None:
        if self._loop is not None:
            async def _shutdown() -> None:
                for server in self._servers:
                    server.close()
                for client_w, upstream_w in list(self._active_event_streams.values()):
                    for writer in (client_w, upstream_w):
                        with suppress(Exception):
                            writer.close()
                self._active_event_streams.clear()
                self._loop.stop()  # type: ignore[union-attr]

            with suppress(Exception):
                asyncio.run_coroutine_threadsafe(_shutdown(), self._loop).result(timeout=3)
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        if self._probe_dir:
            with suppress(OSError):
                dest = Path(self._probe_dir) / f"proxy-{os.getpid()}-{self.port}.json"
                dest.write_text(json.dumps({"port": self.port, "rows": self._probe_rows}), encoding="utf-8")


def output_tail(path: Path, *, literal_secrets: tuple[str, ...] = ()) -> str:
    from core.agent_core.ai.errors import redact_provider_text

    try:
        with path.open("rb") as stream:
            # Leave room to redact secrets that straddle the displayed tail.
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 8192))
            text = stream.read(8192).decode("utf-8", errors="replace")
    except OSError as exc:
        return f"<unavailable: {type(exc).__name__}>"
    return redact_provider_text(text, literal_secrets=literal_secrets)[-3000:].strip() or "<empty>"


def _report_seed_time(tag: str, elapsed: float) -> None:
    print(f"Instance {tag} seeded in {elapsed:.3f}s", file=sys.stderr, flush=True)


@dataclass
class IsolatedAvibeInstance:
    """One fully isolated Avibe Runtime (main.py + ui_server + TLS proxy)."""

    tag: str
    public_host: str
    instance_id: str
    client_id: str
    subject: str
    email: str
    root_dir: Path
    idp: LoopbackOIDCProvider
    cert_path: Path
    key_path: Path
    egress_log_path: Path
    stop_event: threading.Event | None = None
    sock_prefix: str = "avibe-s-"
    ui_port: int = field(init=False)
    tls_proxy: LoopbackTLSProxy = field(init=False)
    fake_claude_state_dir: Path = field(init=False)
    fake_claude_path: Path = field(init=False)
    avibe_home: Path = field(init=False)
    work_dir: Path = field(init=False)
    _sock_dir: tempfile.TemporaryDirectory[str] = field(init=False, repr=False)
    dispatch_socket_path: Path = field(init=False)
    _session_secret: str = field(init=False, repr=False)
    _instance_secret: str = field(init=False, repr=False)
    _processes: list[subprocess.Popen[Any]] = field(default_factory=list, init=False, repr=False)
    _log_handles: list[Any] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        # Keep AF_UNIX socket path well under macOS (104B) and Linux (108B) limits.
        self._sock_dir = tempfile.TemporaryDirectory(prefix=self.sock_prefix, dir="/tmp")
        self.dispatch_socket_path = Path(self._sock_dir.name) / "d.sock"
        self.avibe_home = self.root_dir / "avibe_home"
        self.work_dir = self.root_dir / "workdir"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.fake_claude_state_dir = self.root_dir / "fake_claude_state"
        self.fake_claude_state_dir.mkdir(parents=True, exist_ok=True)
        bin_dir = self.root_dir / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        self.fake_claude_path = bin_dir / "fake-claude"
        self.fake_claude_path.write_text(
            _FAKE_CLAUDE_SCRIPT.format(python=sys.executable),
            encoding="utf-8",
        )
        os.chmod(self.fake_claude_path, 0o755)
        self.set_agent_mode("reply")
        self._session_secret = secrets.token_hex(32)
        self._instance_secret = secrets.token_hex(24)
        self.ui_port = _free_loopback_port()
        self.tls_proxy = LoopbackTLSProxy(
            public_host=self.public_host,
            upstream_port=self.ui_port,
            cert_path=self.cert_path,
            key_path=self.key_path,
            bind_ipv6_localhost=(self.public_host == "localhost"),
        )

    @property
    def origin(self) -> str:
        return f"https://{_authority(self.public_host, self.tls_proxy.port)}"

    def set_agent_mode(self, mode: str) -> None:
        if mode not in ("reply", "error"):
            raise ValueError(f"unsupported agent mode: {mode!r}")
        (self.fake_claude_state_dir / "mode.json").write_text(
            json.dumps({"mode": mode}),
            encoding="utf-8",
        )

    def _child_env(self, role_tag: str) -> dict[str, str]:
        env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}
        home_dir = self.root_dir / "home"
        tmp_dir = self.root_dir / "tmp"
        xdg_config = home_dir / ".config"
        xdg_data = home_dir / ".local" / "share"
        xdg_cache = home_dir / ".cache"
        for d in (home_dir, tmp_dir, xdg_config, xdg_data, xdg_cache, self.avibe_home):
            d.mkdir(parents=True, exist_ok=True)
        env.update(
            {
                "HOME": str(home_dir),
                "AVIBE_HOME": str(self.avibe_home),
                "TMPDIR": str(tmp_dir),
                "XDG_CONFIG_HOME": str(xdg_config),
                "XDG_DATA_HOME": str(xdg_data),
                "XDG_CACHE_HOME": str(xdg_cache),
                "PYTHONPATH": f"{LOOPBACK_GUARD_SITE}{os.pathsep}{REPO_ROOT}",
                "AVIBE_LOOPBACK_GUARD_LOG": str(self.egress_log_path),
                "AVIBE_LOOPBACK_GUARD_TAG": f"{self.tag}:{role_tag}",
                "AVIBE_SCOPE_NATIVE_INVENTORY": "1",
                "AVIBE_FAKE_CLAUDE_STATE_DIR": str(self.fake_claude_state_dir),
                "VIBE_UI_TRUSTED_PROXY_IPS": "127.0.0.1,::1",
                "VIBE_INTERNAL_DISPATCH_SOCKET": str(self.dispatch_socket_path),
                "AVIBE_MODELS_DEV_URL": f"{self.idp.issuer}/fixtures/models-dev.json",
                "AVIBE_BACKEND_MODEL_CATALOG_URL": f"{self.idp.issuer}/fixtures/backend-models.json",
                "AVIBE_UPDATE_METADATA_URL": f"{self.idp.issuer}/fixtures/pypi-avibe-os.json",
                "AVIBE_RELEASE_INDEX_URL": f"{self.idp.issuer}/fixtures/releases.json",
                "VIBE_MODEL_HUB_ENGINE_OFFLINE": "1",
                "VIBE_SHOW_RUNTIME_OFFLINE": "1",
                "VIBE_TMUX_OFFLINE": "1",
                "VIBE_GIT_OFFLINE": "1",
                "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0",
                "VIBE_INSTALL_SKIP_ASKILL": "1",
                "VIBE_ASKILL_AUTO_UPDATE": "0",
                "VIBE_DISABLE_STDOUT_LOGGING": "1",
                "npm_config_offline": "true",
                "HTTP_PROXY": "",
                "HTTPS_PROXY": "",
                "ALL_PROXY": "",
                "NO_PROXY": "127.0.0.1,::1,localhost,inst-a.localhost,inst-b.localhost",
                "no_proxy": "127.0.0.1,::1,localhost,inst-a.localhost,inst-b.localhost",
            }
        )
        return env

    def _seed_config_and_state(self) -> None:
        config_dir = self.avibe_home / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_payload = {
            "mode": "self_host",
            "version": "v2",
            "setup_completed": True,
            "runtime": {
                "default_cwd": str(self.work_dir),
                "log_level": "INFO",
            },
            "ui": {
                "setup_host": "127.0.0.1",
                "setup_port": self.ui_port,
                "auto_open_browser": False,
                "open_browser": False,
            },
            "update": {
                "auto_update": False,
                "check_interval_minutes": 0,
            },
            "model_hub": {
                "enabled": False,
            },
            "agents": {
                "default_backend": "claude",
                "claude": {
                    "enabled": True,
                    "cli_path": str(self.fake_claude_path),
                    "default_model": "claude-smoke",
                    "permission_mode": "bypassPermissions",
                },
                "vibey": {"enabled": False},
                "codex": {"enabled": False},
                "opencode": {"enabled": False},
                "antigravity": {"enabled": False},
            },
            "remote_access": {
                "vibe_cloud": {
                    "enabled": True,
                    "public_url": self.origin,
                    "redirect_uri": f"https://{self.public_host}/auth/callback",
                    "instance_id": self.instance_id,
                    "instance_kind": "personal",
                    "client_id": self.client_id,
                    "issuer": self.idp.issuer,
                    "authorization_endpoint": f"{self.idp.issuer}/oauth/authorize",
                    "token_endpoint": f"{self.idp.issuer}/oauth/token",
                    "jwks_uri": f"{self.idp.issuer}/oauth/jwks",
                    "session_secret": self._session_secret,
                    "backend_url": self.idp.issuer,
                    "instance_secret": self._instance_secret,
                    "auto_recovery": False,
                }
            },
        }
        config_path = config_dir / "config.json"
        config_path.write_text(json.dumps(config_payload, indent=2), encoding="utf-8")
        os.chmod(config_path, 0o600)

        # Initialize SQLite schema and set default agent to claude in an isolated subprocess
        # so parent process never mutates global paths or opens child SQLite directly.
        seed_code = "\n".join(
            [
                "from core.vibe_agents import VibeAgentStore",
                "from storage import projects_service",
                "from storage.db import get_cached_sqlite_engine",
                "store = VibeAgentStore(track_changes=False)",
                "store.ensure_builtin_default_agents(['claude'])",
                "store.set_default_agent_name('claude')",
                "store.close()",
                "engine = get_cached_sqlite_engine()",
                "with engine.begin() as conn:",
                f"    projects_service.create_project(conn, {str(self.work_dir)!r}, display_name='Smoke Workspace')",
            ]
        )
        self._run_seed(seed_code)

    def _redact(self, text: str) -> str:
        from core.agent_core.ai.errors import redact_provider_text

        return redact_provider_text(text, literal_secrets=(self._session_secret, self._instance_secret))

    def _output_tail(self, path: Path) -> str:
        return output_tail(path, literal_secrets=(self._session_secret, self._instance_secret))

    def terminal(self, *argv: str, say: str, timeout: float = 30.0) -> str:
        """Run ``vibe`` by hand at a terminal of this computer, and answer the one question it asks."""
        import pty

        ours, its = pty.openpty()
        proc = subprocess.Popen([sys.executable, "-m", "vibe", *argv], cwd=str(REPO_ROOT), env=self._child_env("terminal"),
                                stdin=its, stdout=its, stderr=its, start_new_session=True)
        register_owned_process(proc, founded_group=True)
        os.close(its)
        os.write(ours, (say + "\n").encode())
        shown = b""
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if select.select([ours], [], [], 0.2)[0]:
                    try:
                        shown += os.read(ours, 4096)
                    except OSError:  # Linux says so when the other end is closed.
                        break
                elif proc.poll() is not None:
                    break
        finally:
            reap_child(proc, close_stdin=False, grace=5.0, kill_wait=2.0, founded_group=True)
            os.close(ours)
        return self._redact(shown.decode("utf-8", errors="replace"))

    def _run_seed(self, seed_code: str, timeout: float = 30.0) -> None:
        # Pipes can fill while we poll. Keep the one-shot all-thread dump separate
        # so even a noisy import can't block it or push it out of the stderr tail.
        with tempfile.TemporaryDirectory(dir=self.root_dir) as tmp:
            stdout, stderr, stacks = (Path(tmp) / name for name in ("stdout", "stderr", "stacks"))
            dump_after = max(timeout - 3.0, timeout / 2)
            code = (
                "import faulthandler\n"
                f"trace = open({str(stacks)!r}, 'wb')\n"
                f"faulthandler.dump_traceback_later({dump_after}, file=trace, exit=False)\n"
                + seed_code
            )
            started = time.monotonic()
            with stdout.open("wb") as out, stderr.open("wb") as err:
                seed_proc = subprocess.Popen(
                    [sys.executable, "-u", "-c", code],
                    cwd=str(REPO_ROOT),
                    env=self._child_env("seed"),
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=err,
                    start_new_session=True,
                )
            register_owned_process(seed_proc, founded_group=True)
            self._processes.append(seed_proc)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self.stop_event is not None and self.stop_event.is_set():
                    raise RuntimeError(f"Instance {self.tag} seed cancelled by stop signal")
                if seed_proc.poll() is not None:
                    break
                time.sleep(0.05)
            if seed_proc.poll() is None:
                reap_child(seed_proc, close_stdin=False, grace=5.0, kill_wait=2.0, founded_group=True)
                self._processes.remove(seed_proc)
                dump = ""
                with suppress(OSError):
                    dump = stacks.read_text(errors="replace")
                raise RuntimeError(
                    f"Timed out seeding isolated state for {self.tag} after {timeout}s\n"
                    f"stdout tail: {self._output_tail(stdout)}\nstderr tail: {self._output_tail(stderr)}\n"
                    f"Python stacks:\n{dump or '<no dump before deadline>'}"
                )
            unregister_owned_process(seed_proc)
            self._processes.remove(seed_proc)
            if seed_proc.returncode != 0:
                raise RuntimeError(f"Failed to seed isolated state for {self.tag}: {self._output_tail(stderr)}")
            _report_seed_time(self.tag, time.monotonic() - started)

    def _spawn(self, argv: list[str], role_tag: str) -> subprocess.Popen[bytes]:
        log_path = self.root_dir / f"{role_tag}.log"
        handle = log_path.open("ab")
        self._log_handles.append(handle)
        proc = subprocess.Popen(
            argv,
            cwd=str(REPO_ROOT),
            env=self._child_env(role_tag),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        register_owned_process(proc, founded_group=True)
        self._processes.append(proc)
        return proc

    def _wait_ready(self, timeout: float = 35.0) -> None:
        deadline = time.monotonic() + timeout
        dispatch_sock = self.dispatch_socket_path
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        last_err = "no readiness poll before deadline"
        while time.monotonic() < deadline:
            if self.stop_event is not None and self.stop_event.is_set():
                raise RuntimeError(f"Instance {self.tag} startup cancelled by stop signal")
            for proc, handle in zip(self._processes, self._log_handles, strict=True):
                if proc.poll() is not None:
                    path = Path(handle.name)
                    details = [
                        f"Child process exited prematurely (pid={proc.pid}, code={proc.returncode}) for {self.tag}",
                        f"{path.stem} stdout/stderr tail: {self._output_tail(path)}",
                    ]
                    raise RuntimeError("\n".join(details + self._service_log_tails()))
            if dispatch_sock.exists():
                try:
                    import http.client

                    conn = http.client.HTTPSConnection(
                        "127.0.0.1",
                        self.tls_proxy.port,
                        timeout=2,
                        context=ssl_ctx,
                    )
                    try:
                        conn.request(
                            "GET",
                            "/api/session",
                            headers={"Host": _authority(self.public_host, self.tls_proxy.port)},
                        )
                        resp = conn.getresponse()
                        body = resp.read()
                        if resp.status == 200 and b'"remote":true' in body.replace(b" ", b""):
                            return
                        last_err = f"waiting for /api/session remote=true, status={resp.status} body={body[:120]!r}"
                    finally:
                        conn.close()
                except Exception as exc:
                    last_err = f"waiting for /api/session: {type(exc).__name__}: {exc}"
            else:
                last_err = "waiting for dispatch socket"
            time.sleep(0.15)
        details = [f"Instance {self.tag} did not become ready within {timeout}s ({self._redact(last_err)})"]
        for proc, handle in zip(self._processes, self._log_handles):
            path = Path(handle.name)
            state = "alive" if proc.poll() is None else f"exited code={proc.returncode}"
            details.append(f"{path.stem} pid={proc.pid} {state}, output tail: {self._output_tail(path)}")
        raise RuntimeError("\n".join(details + self._service_log_tails()))

    def _service_log_tails(self) -> list[str]:
        # The isolated environment disables service stdout logging.
        details = []
        for name in ("vibe_remote.log", "vibe_ui.log"):
            log = self.avibe_home / "logs" / name
            if log.is_file():
                details.append(f"{name} tail: {self._output_tail(log)}")
        return details

    def start(self) -> None:
        if self.stop_event is not None and self.stop_event.is_set():
            raise RuntimeError(f"Instance {self.tag} startup cancelled by stop signal")
        try:
            self.tls_proxy.start()
            self.idp.register_client(
                OIDCClientSpec(
                    client_id=self.client_id,
                    instance_id=self.instance_id,
                    public_host=self.public_host,
                    tls_port=self.tls_proxy.port,
                    subject=self.subject,
                    email=self.email,
                )
            )
            self._seed_config_and_state()
            if self.stop_event is not None and self.stop_event.is_set():
                raise RuntimeError(f"Instance {self.tag} startup cancelled by stop signal")
            self._spawn([sys.executable, str(REPO_ROOT / "main.py")], "controller")
            self._spawn(
                [
                    sys.executable,
                    "-c",
                    f"from vibe.ui_server import run_ui_server; run_ui_server('127.0.0.1', {self.ui_port})",
                ],
                "ui_server",
            )
            self._wait_ready()
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        self.tls_proxy.stop()
        for proc in reversed(self._processes):
            if proc.poll() is None:
                with suppress(OSError):
                    os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + 5.0
        for proc in reversed(self._processes):
            remaining = max(0.0, deadline - time.monotonic())
            with suppress(OSError, subprocess.TimeoutExpired):
                reap_child(proc, close_stdin=False, grace=remaining, kill_wait=2.0, founded_group=True)
        self._processes.clear()
        for handle in self._log_handles:
            with suppress(Exception):
                handle.close()
        self._log_handles.clear()
        with suppress(Exception):
            self._sock_dir.cleanup()


class BrowserMainFlowHarness:
    """Orchestrates one or two isolated instances + control API for Playwright or pytest."""

    def __init__(
        self,
        *,
        host_a: str = "localhost",
        host_b: str | None = None,
        root_dir: Path | None = None,
        stop_event: threading.Event | None = None,
        sock_prefix: str = "avibe-s-",
    ) -> None:
        self.stop_event = stop_event
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if root_dir is None:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="avibe-main-flow-smoke-")
            self.root_dir = Path(self._temp_dir.name)
        else:
            self.root_dir = root_dir
            self.root_dir.mkdir(parents=True, exist_ok=True)
        self.egress_log_path = self.root_dir / "non_loopback_egress.jsonl"
        self.idp = LoopbackOIDCProvider()
        hostnames = (host_a, host_b) if host_b else (host_a,)
        self.cert_path, self.key_path = _generate_loopback_tls_cert(self.root_dir, hostnames)
        self.instances: dict[str, IsolatedAvibeInstance] = {
            "a": IsolatedAvibeInstance(
                tag="a",
                public_host=host_a,
                instance_id="inst-smoke-a",
                client_id="avibe-smoke-client-a",
                subject="smoke-owner-sub-a",
                email="smoke-owner-a@example.test",
                root_dir=self.root_dir / "instance_a",
                idp=self.idp,
                cert_path=self.cert_path,
                key_path=self.key_path,
                egress_log_path=self.egress_log_path,
                stop_event=self.stop_event,
                sock_prefix=sock_prefix,
            )
        }
        if host_b:
            self.instances["b"] = IsolatedAvibeInstance(
                tag="b",
                public_host=host_b,
                instance_id="inst-smoke-b",
                client_id="avibe-smoke-client-b",
                subject="smoke-owner-sub-b",
                email="smoke-owner-b@example.test",
                root_dir=self.root_dir / "instance_b",
                idp=self.idp,
                cert_path=self.cert_path,
                key_path=self.key_path,
                egress_log_path=self.egress_log_path,
                stop_event=self.stop_event,
                sock_prefix=sock_prefix,
            )
        self._control_server: ThreadingHTTPServer | None = None
        self._control_thread: threading.Thread | None = None
        self.control_port = 0

    @property
    def control_url(self) -> str:
        return f"http://127.0.0.1:{self.control_port}"

    def read_egress_audit(self) -> list[dict[str, Any]]:
        if not self.egress_log_path.exists():
            return []
        entries: list[dict[str, Any]] = []
        for line in self.egress_log_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            with suppress(json.JSONDecodeError):
                entries.append(json.loads(line))
        return entries

    def _start_control_server(self) -> None:
        harness = self

        class ControlHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0:
                    return {}
                return json.loads(self.rfile.read(length).decode("utf-8"))

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/__control/info":
                    self._send_json(200, harness.public_info())
                    return
                if parsed.path == "/__control/egress-audit":
                    entries = harness.read_egress_audit()
                    self._send_json(200, {"count": len(entries), "attempts": entries})
                    return
                if parsed.path == "/__control/idp-stats":
                    self._send_json(200, harness.idp.stats())
                    return
                if parsed.path == "/__control/event-stream-stats":
                    params = urllib.parse.parse_qs(parsed.query)
                    tag = (params.get("instance") or ["a"])[0]
                    inst = harness.instances.get(tag)
                    if inst is None:
                        self._send_json(404, {"error": "unknown_instance"})
                        return
                    self._send_json(200, inst.tls_proxy.event_stream_stats())
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                body = self._read_json()
                if parsed.path == "/__control/idp-mode":
                    consent_ui = body.get("consent_ui")
                    harness.idp.set_mode(
                        str(body.get("mode", "normal")),
                        consent_ui=bool(consent_ui) if consent_ui is not None else None,
                    )
                    self._send_json(200, {"ok": True, "mode": body.get("mode", "normal")})
                    return
                if parsed.path == "/__control/owner-passkeys":
                    harness.idp.owner_passkeys = list(body["passkeys"])
                    self._send_json(200, {"ok": True})
                    return
                if parsed.path == "/__control/agent-mode":
                    tag = str(body.get("instance", "a"))
                    inst = harness.instances.get(tag)
                    if inst is None:
                        self._send_json(404, {"error": "unknown_instance"})
                        return
                    mode = str(body.get("mode", "reply"))
                    inst.set_agent_mode(mode)
                    self._send_json(200, {"ok": True, "instance": tag, "mode": mode})
                    return
                if parsed.path == "/__control/drop-events":
                    tag = str(body.get("instance", "a"))
                    inst = harness.instances.get(tag)
                    if inst is None:
                        self._send_json(404, {"error": "unknown_instance"})
                        return
                    dropped = inst.tls_proxy.drop_event_streams()
                    self._send_json(200, {"ok": True, "instance": tag, "dropped": dropped})
                    return
                if parsed.path == "/__control/terminal":
                    inst = harness.instances[str(body.get("instance", "a"))]
                    self._send_json(200, {"shown": inst.terminal(*map(str, body["argv"]), say=str(body.get("say", "")))})
                    return
                self._send_json(404, {"error": "not_found"})

        self._control_server = ThreadingHTTPServer(("127.0.0.1", 0), ControlHandler)
        self.control_port = int(self._control_server.server_address[1])
        self._control_thread = threading.Thread(
            target=self._control_server.serve_forever,
            name="smoke-control-server",
            daemon=True,
        )
        self._control_thread.start()

    def public_info(self) -> dict[str, Any]:
        """Sanitized metadata for test clients (never includes secrets or cookies)."""
        cert = x509.load_pem_x509_certificate(self.cert_path.read_bytes())
        spki = cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        return {
            "tls_spki_sha256": base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii"),
            "control_url": self.control_url,
            "idp_origin": self.idp.issuer,
            "instances": {
                tag: {
                    "tag": tag,
                    "origin": inst.origin,
                    "host": inst.public_host,
                    "port": inst.tls_proxy.port,
                    "local_origin": f"http://127.0.0.1:{inst.ui_port}",
                    "instance_id": inst.instance_id,
                    "subject": inst.subject,
                    "email": inst.email,
                }
                for tag, inst in self.instances.items()
            },
        }

    def start(self) -> dict[str, Any]:
        self.idp.start()
        try:
            for inst in self.instances.values():
                inst.start()
            self._start_control_server()
            return self.public_info()
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        if self._control_server is not None:
            self._control_server.shutdown()
            self._control_server.server_close()
            self._control_server = None
        if self._control_thread is not None:
            self._control_thread.join(timeout=3)
            self._control_thread = None
        for inst in reversed(list(self.instances.values())):
            inst.stop()
        self.idp.stop()
        if self._temp_dir is not None:
            with suppress(Exception):
                self._temp_dir.cleanup()
            self._temp_dir = None

    def __enter__(self) -> BrowserMainFlowHarness:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run isolated loopback Avibe harness for browser main-flow smoke.")
    parser.add_argument("--host-a", default="localhost")
    parser.add_argument("--host-b", default=None)
    parser.add_argument("--ready-file", default=None)
    parser.add_argument("--sock-prefix", default="avibe-s-")
    args = parser.parse_args(argv)

    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    harness = BrowserMainFlowHarness(
        host_a=args.host_a,
        host_b=args.host_b,
        stop_event=stop_event,
        sock_prefix=args.sock_prefix,
    )
    try:
        try:
            info = harness.start()
        except RuntimeError:
            if stop_event.is_set():
                return 0
            raise
        payload = json.dumps(info, separators=(",", ":"))
        if args.ready_file:
            Path(args.ready_file).write_text(payload, encoding="utf-8")
        sys.stdout.write(payload + "\n")
        sys.stdout.flush()
        while not stop_event.is_set():
            stop_event.wait(timeout=0.5)
    finally:
        harness.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
