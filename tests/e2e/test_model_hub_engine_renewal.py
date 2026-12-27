"""MH-QUOTA-007: distinguish loss of renewal from loss of usable access on the pinned engine."""

import asyncio
import json
import secrets
import socket
import ssl
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from config.v2_config import ModelHubConfig
from core.handlers.model_hub.adapter import SubscriptionRecovery
from tests.e2e.test_model_hub_engine_contract import _await
from tests.e2e.test_model_hub_runtime import _isolated_engine_adapter
from tests.scenario_harness.model_hub import MemoryModelHubStore, service_for
from tests.test_model_hub_l3 import _source
from vibe.model_hub_runtime.client import EngineClient

pytestmark = pytest.mark.e2e_model_hub
_MODEL = "claude-sonnet-4-6"
_GRANT = "claude-renewal.json"


@contextmanager
def _provider(tmp_path):
    """Terminate the synthetic grant's two HTTPS endpoints on loopback. Never forward a request."""
    cert, key = tmp_path / "fixture.pem", tmp_path / "fixture.key"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", key, "-out", cert, "-subj", "/CN=platform.claude.com",
        "-addext", "subjectAltName=DNS:platform.claude.com,DNS:api.anthropic.com",
    ], check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    access, refresh = secrets.token_hex(20), secrets.token_hex(20)
    pending, respond = threading.Event(), threading.Event()
    replies, messages, errors = [], [], []
    provider = SimpleNamespace(cert=cert, pending=pending, respond=respond, replies=replies,
                               messages=messages, errors=errors, rejected_at=None)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_CONNECT(self):
            self.close_connection = True
            try:
                assert self.path in ("platform.claude.com:443", "api.anthropic.com:443")
                if replies == [400, 400, 200] and self.path == "api.anthropic.com:443":
                    # The profile lookup is not another inference. Refuse it without a tunnel.
                    return
                self.send_response_only(200)
                self.end_headers()
                with tls.wrap_socket(self.connection, server_side=True) as conn:
                    Provider(conn, self.client_address, self.server)
            except Exception as exc:
                errors.append(type(exc).__name__)
                pending.set()

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/oauth/token":
                assert request["grant_type"] == "refresh_token" and request["refresh_token"] == refresh
                assert len(replies) < 3
                pending.set()
                # Observe the engine's restart state before releasing each renewal result.
                assert respond.wait(30)
                status = 400 if len(replies) < 2 else 200
                replies.append(status)
                if status == 400:
                    body = {"error": "invalid_grant", "error_description": "Refresh token expired"}
                else:
                    body = {"access_token": secrets.token_hex(20), "refresh_token": secrets.token_hex(20),
                            "expires_in": 43200, "token_type": "Bearer"}
            else:
                assert self.path == "/v1/messages?beta=true" and replies == [400]
                assert self.headers["Authorization"] == f"Bearer {access}" and request["model"] == _MODEL
                status = (200, 401)[len(messages)]
                messages.append(status)
                if status == 200:
                    body = {"id": "msg_fixture", "type": "message", "role": "assistant", "model": _MODEL,
                            "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                            "usage": {"input_tokens": 1, "output_tokens": 1}}
                else:
                    body = {"type": "error", "error": {"type": "authentication_error", "message": "Invalid bearer token"}}
            data = json.dumps(body).encode()
            if status == 401:
                provider.rejected_at = datetime.now(timezone.utc)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            provider.grant = {"type": "claude", "email": "fixture@example.invalid", "access_token": access,
                              "refresh_token": refresh, "proxy_url": f"http://127.0.0.1:{server.server_port}"}
            yield provider
        finally:
            respond.set()
            server.shutdown()
            thread.join()


async def test_refused_renewal_then_verified_access_rejection_and_recovery(tmp_path, monkeypatch):
    """Only a newer success restores a blocked Source. Restarting with the same grant cannot."""
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        pytest.skip("requires the loopback-only network namespace used by the Model Hub E2E workflow")

    with (
        _provider(tmp_path) as provider,
        _isolated_engine_adapter(tmp_path, monkeypatch, extra_engine_env={"SSL_CERT_FILE": str(provider.cert)}) as adapter,
    ):
        source = _source("src_renewal01", "Subscription", vendor="anthropic", protocol="anthropic", model_id=_MODEL)
        source.kind, source.billing = "subscription", "monthly"
        store = adapter.state_store
        source.credential_ref = store.bind_oauth_credential(source.id, source.vendor, _GRANT)
        prefix = store.credential_metadata(source.credential_ref)["prefix"]
        expires = datetime.fromtimestamp(int(time.time()) + 120, timezone.utc)
        store.write_oauth_auth_file(_GRANT, dict(provider.grant, prefix=prefix, expired=expires.isoformat()))
        service = service_for(tmp_path, MemoryModelHubStore(ModelHubConfig(sources=[source])), adapter)

        async def check_source(status):
            (item,) = await service.read_sources()
            assert item["state"]["status"] == status
            if status == "needs_action":
                assert service.store.load().sources[0].state.detail_key == "models.source.needs_action.oauth_expired"

        async def start():
            provider.pending.clear()
            provider.respond.clear()
            client = EngineClient(await asyncio.to_thread(adapter.supervisor.ensure_running))
            assert await asyncio.to_thread(provider.pending.wait, 60)
            assert not provider.errors
            return client

        def inventory():
            (row,) = client.credential_inventory_v8()["files"]
            assert row["name"] == _GRANT and row["provider"] == "claude"
            return row

        async def observe(state, *, inference=False):
            def match():
                assert not provider.errors
                row = inventory()
                if row["renewal_state"] == state and (not inference or row["inference_verified"]):
                    return row

            return await asyncio.to_thread(_await, match, what=state)

        client = await start()
        provider.respond.set()
        refused = await observe("sign_in_required")
        assert refused["requires_sign_in"] is True and refused["unavailable"] is False
        assert not refused["inference_verified"] and not refused["renewal_verified"]
        await check_source("needs_action")

        # The v8 timestamps have second precision. Complete the answer strictly after the refusal and mark.
        await asyncio.sleep(1.1)
        connection = client.connection
        async with httpx.AsyncClient(base_url=connection.base_url, trust_env=False) as http:
            async def infer():
                return await http.post(
                    "/v1/messages", headers={"x-api-key": connection.gateway_token, "anthropic-version": "2023-06-01"},
                    json={"model": f"{prefix}/{_MODEL}", "max_tokens": 16, "stream": False,
                          "messages": [{"role": "user", "content": "ok"}]},
                )

            answer = await infer()
            assert answer.status_code == 200 and answer.json()["content"][0]["text"] == "ok"
            served = await observe("sign_in_required", inference=True)
            assert served["last_inference_verified_at"] > refused["renewal_event"]["occurred_at"]
            assert served["requires_sign_in"] is True and served["unavailable"] is False
            assert datetime.fromisoformat(served["access_token_expires_at"].replace("Z", "+00:00")) == expires
            await check_source("standby")

            assert (await infer()).status_code in (401, 503)
            assert provider.messages == [200, 401]
            rejected = await observe("expired_sign_in_required", inference=True)
            assert rejected["last_inference_verified_at"] == served["last_inference_verified_at"]
            assert rejected["requires_sign_in"] is True and rejected["unavailable"] is True
            assert provider.rejected_at is not None and provider.rejected_at < expires
            # v8 omits the deadline for a rejected token. Avibe must act on the typed state alone.
            assert "access_token_expires_at" not in rejected, "v8 now reports expiry on a rejected token"
            await check_source("needs_action")

        await asyncio.to_thread(adapter.supervisor.stop)
        # Let this very token expire. No clock substitution or rewriting the watched file.
        await asyncio.sleep(max(0, expires.timestamp() - time.time() + 1))
        assert datetime.now(timezone.utc) >= expires
        for state in ("expired_sign_in_required", "renewal_verified"):
            client = await start()
            before = await asyncio.to_thread(inventory)
            assert before["requires_sign_in"] is False and before["renewal_verified"] is False
            assert datetime.fromisoformat(before["access_token_expires_at"].replace("Z", "+00:00")) == expires
            reports = await adapter.subscription_sign_in_required({source.id: (source.vendor, source.credential_ref)})
            report = reports[source.id]
            assert isinstance(report, SubscriptionRecovery) and report.access_token_expires_at == expires
            assert report.renewed_at is None and report.inference_at is None
            await check_source("needs_action")
            provider.respond.set()
            after = await observe(state)
            if state == "expired_sign_in_required":
                assert provider.replies == [400, 400] and after["requires_sign_in"] is True
                assert after["renewal_event"]["occurred_at"] > refused["renewal_event"]["occurred_at"]
                await check_source("needs_action")
            else:
                assert after["requires_sign_in"] is False and after["renewal_verified"] is True
                assert after["last_renewal_verified_at"]
                assert datetime.fromisoformat(after["access_token_expires_at"].replace("Z", "+00:00")) > expires
                await check_source("standby")
            await asyncio.to_thread(adapter.supervisor.stop)
        assert not provider.errors
        assert provider.replies == [400, 400, 200] and provider.messages == [200, 401]
