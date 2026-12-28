"""chatgpt.com on loopback, for a made-up ChatGPT sign-in in the pinned engine. Nothing leaves the machine."""

from __future__ import annotations

import base64
import http.client
import json
import secrets
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

HOST = "chatgpt.com"
RESPONSES = "/backend-api/codex/responses"
# openai/codex#13724, as OpenAI answers a history that another account encrypted.
REFUSAL = {"error": {
    "message": "Encrypted content organization_id did not match the target organization.",
    "type": "invalid_request_error", "param": None, "code": "invalid_encrypted_content",
}}


def _jwt(claims: dict) -> str:
    parts = (json.dumps(part).encode() for part in ({"alg": "none", "typ": "JWT"}, claims))
    return ".".join([*(base64.urlsafe_b64encode(part).rstrip(b"=").decode() for part in parts), "c2lnbmF0dXJl"])


@contextmanager
def chatgpt_subscription(
    tmp_path: Path, answers_url: str, *, refuses: Callable[[dict], bool] = lambda _body: False, in_stream: bool = False,
) -> Iterator[SimpleNamespace]:
    """The grant to write for the engine, the certificate it must trust, and each inference body it was sent.

    What is not refused is answered by the Responses stand-in at ``answers_url``. ``in_stream`` says the refusal as the
    first event of a stream with status 200 instead of with status 400.
    """

    cert, key = tmp_path / "chatgpt.pem", tmp_path / "chatgpt.key"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-keyout", key, "-out", cert,
        "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=DNS:{HOST}",
    ], check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    vendor = SimpleNamespace(cert=cert, bodies=[], refused=0, others=[], errors=[])

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_CONNECT(self):
            self.close_connection = True
            if self.path != f"{HOST}:443":
                vendor.others.append(self.path)
                self.send_error(403)
                return
            try:
                self.send_response_only(200)
                self.end_headers()
                with tls.wrap_socket(self.connection, server_side=True) as connection:
                    Vendor(connection, self.client_address, self.server)
            except (OSError, ssl.SSLError) as exc:
                vendor.errors.append(repr(exc))

    class Vendor(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _answer(self, status, headers, payload):
            self.close_connection = True
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            vendor.others.append(self.path)
            self._answer(404, {"Content-Type": "application/json"}, b"{}")

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path != RESPONSES:
                vendor.others.append(self.path)
                self._answer(404, {"Content-Type": "application/json"}, b"{}")
                return
            body = json.loads(raw)
            vendor.bodies.append(body)
            if refuses(body):
                vendor.refused += 1
                if in_stream:
                    event = {"type": "response.failed", "response": {"id": "resp_1", "status": "failed", **REFUSAL}}
                    self._answer(200, {"Content-Type": "text/event-stream"},
                                 f"event: response.failed\ndata: {json.dumps(event)}\n\n".encode())
                    return
                self._answer(400, {"Content-Type": "application/json"}, json.dumps(REFUSAL).encode())
                return
            answers = urlsplit(answers_url)
            upstream = http.client.HTTPConnection(answers.hostname, answers.port, timeout=30)
            try:
                upstream.request("POST", "/v1/responses", raw, {
                    "Content-Type": "application/json", "Authorization": "Bearer made-up"})
                response = upstream.getresponse()
                self._answer(response.status, {"Content-Type": response.headers["Content-Type"]}, response.read())
            finally:
                upstream.close()

    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            vendor.grant = {
                "type": "codex", "email": "nobody@example.invalid", "account_id": "made-up",
                "access_token": secrets.token_hex(20), "refresh_token": secrets.token_hex(20),
                # The engine reads the plan here, and offers the models of that plan.
                "id_token": _jwt({"email": "nobody@example.invalid", "https://api.openai.com/auth": {
                    "chatgpt_account_id": "made-up", "chatgpt_plan_type": "pro"}}),
                "expired": datetime.fromtimestamp(time.time() + 30 * 86400, timezone.utc).isoformat(timespec="seconds"),
                "proxy_url": f"http://127.0.0.1:{server.server_port}",
            }
            yield vendor
        finally:
            server.shutdown()
            thread.join()
