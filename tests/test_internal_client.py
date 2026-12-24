"""Tests for ``vibe.internal_client``.

The UI server uses this module to reach the controller's Unix socket to
start fire-and-forget turns and run the turn-control surface (cancel /
send-now / turn-state). We cover the socket-missing degradation and the
round-trip shape of each call against a fake ASGI app via
``httpx.ASGITransport`` (skips uvicorn).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vibe import internal_client


def _bind_socket_path(target: Path) -> Path:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(target))
    finally:
        listener.close()
    os.chmod(target, 0o600)
    return target


@pytest.fixture
def socket_path():
    # macOS's sockaddr_un length applies to the string passed to bind, so use a
    # short path rather than pytest's deliberately descriptive temp directory.
    with tempfile.TemporaryDirectory(prefix="avibe-uds-", dir="/tmp") as directory:
        yield _bind_socket_path(Path(directory) / "dispatch.sock")


@pytest.mark.skipif(os.name != "posix" or not hasattr(socket, "AF_UNIX"), reason="requires POSIX UDS")
def test_cold_sync_unix_requests_do_not_load_httpx(socket_path, tmp_path):
    # Unlike MockTransport tests, exercise actual HTTP framing and a lost
    # response in a process that has not imported the UI's client stack.
    from http.server import BaseHTTPRequestHandler
    from socketserver import UnixStreamServer

    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            requests.append((self.command, self.path, None))
            self.reply(200, {"ok": True, "service": "vibe-remote-internal", "version": 1})

        def do_POST(self):
            assert self.headers["Content-Type"] == "application/json"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.command, self.path, body))
            if self.path == "/internal/events":
                self.reply(503, {"error": "busy"})
            elif body.get("case") == "timeout":
                # Wait for the caller's read deadline, not a sleep in the server.
                self.connection.settimeout(3)
                assert self.connection.recv(1) == b""
            elif body.get("case") == "old":
                self.reply(404, {"detail": "Not Found"})
            elif body.get("case") == "broken":
                self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n{}")
            elif self.path == "/internal/skill-observations":
                self.reply(202, {"status": "queued"})
            else:
                self.reply(200, {"version": 1, "exit_code": 0, "execution": "completed",
                                 "payload": {"ok": True, "message": "café"}}, chunked=True)

        def reply(self, status, data, *, chunked=False):
            content = json.dumps(data, ensure_ascii=False).encode()
            self.send_response_only(status)
            self.send_header("Content-Type", "application/json")
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for chunk in (content[:5], content[5:]):
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.write(b"0\r\n\r\n")
            else:
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

    probe = '''
import sys
from pathlib import Path
from vibe import internal_client as ipc

# Browser-channel errors share a base with mobile health checks, not their timezone validation.
assert "zoneinfo" not in sys.modules
sock = Path(sys.argv[1])
for missing in (sock.with_name("missing"), sock.with_name("refused")):
    assert ipc.health_identity_sync(missing) is None
    assert ipc.health_sync(missing) is False
    try:
        ipc.control_request_sync({}, socket_path=missing, timeout=1)
    except ipc.InternalServerUnavailable:
        pass
    else:
        raise AssertionError("expected a failed connection")
assert ipc.health_identity_sync(sock)["version"] == 1
assert ipc.record_skill_observation_sync({"name": "demo"}, socket_path=sock, timeout=2) == {"status": "queued"}
assert ipc.control_request_sync({"text": "café"}, socket_path=sock, timeout=None)["payload"]["message"] == "café"
refused = ipc.control_request_sync({"case": "old"}, socket_path=sock, timeout=2)
assert refused["execution"] == "not_executed" and refused["payload"]["code"] == "service_unavailable"
try:
    ipc.publish_event_sync("changed", {"text": "café"}, socket_path=sock)
except ipc.InternalServerUnavailable as exc:
    assert "503" in str(exc) and "busy" in str(exc)
else:
    raise AssertionError("expected a rejected publish")
for case in ("broken", "timeout"):
    try:
        ipc.control_request_sync({"case": case}, socket_path=sock, timeout=0.1)
    except ipc.InternalServerTimeout as exc:
        assert "may have executed" in str(exc)
    else:
        raise AssertionError("lost receipt must not invite replay")
assert "httpx" not in sys.modules
'''
    _bind_socket_path(socket_path.with_name("refused"))
    socket_path.unlink()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AVIBE_", "VIBE_"))}
    env.update(HOME=str(tmp_path), AVIBE_HOME=str(tmp_path / "avibe"), PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    with UnixStreamServer(str(socket_path), Handler) as server:
        socket_path.chmod(0o600)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            result = subprocess.run([sys.executable, "-c", probe, str(socket_path)], cwd=tmp_path,
                                    env=env, text=True, capture_output=True, timeout=15)
        finally:
            server.shutdown()
            thread.join()
    assert result.returncode == 0, result.stderr
    assert requests == [
        ("GET", "/internal/health", None),
        ("POST", "/internal/skill-observations", {"name": "demo"}),
        ("POST", "/internal/control", {"text": "café"}),
        ("POST", "/internal/control", {"case": "old"}),
        ("POST", "/internal/events", {"type": "changed", "data": {"text": "café"}}),
        ("POST", "/internal/control", {"case": "broken"}),
        ("POST", "/internal/control", {"case": "timeout"}),
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows uses TCP for control IPC")
def test_unary_reads_share_only_the_same_live_socket(socket_path):
    accepted = []
    requests = []
    payload = b'{"ok":true,"service":"vibe-remote-internal","version":1}'

    async def respond(reader, writer):
        accepted.append(writer)
        try:
            while True:
                headers = await reader.readuntil(b"\r\n\r\n")
                requests.append(headers)
                if len(requests) == 5:
                    return  # peer drops a reused connection before sending headers
                writer.write(b"HTTP/1.1 200 OK\r\nSet-Cookie: hidden=1; Path=/\r\nContent-Length: "
                             + str(len(payload)).encode() + b"\r\n\r\n" + payload)
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    async def bind():
        socket_path.unlink()
        server = await asyncio.start_unix_server(respond, path=str(socket_path))
        socket_path.chmod(0o600)
        return server

    async def exercise():
        async with await bind():
            assert await internal_client.health_identity(socket_path)
            assert await internal_client.health_identity(socket_path)
            assert (await internal_client.turn_state("ses_x", socket_path=socket_path))["status_code"] == 200
            assert len(accepted) == 1
            socket_path.chmod(0o666)
            assert await internal_client.health_identity(socket_path) is None
            assert len(requests) == 3
            async with await bind():
                assert await internal_client.health_identity(socket_path)
                assert len(accepted) == 2
                assert await internal_client.health_identity(socket_path)
                assert len(accepted) == 3 and len(requests) == 6
                assert all(b"\r\ncookie:" not in request.lower() for request in requests)

    asyncio.run(exercise())


def test_unary_windows_descriptor_rotation_and_shutdown(monkeypatch):
    from core import control_ipc

    opened = []
    sent = []
    port = [1234]
    instance = ["a"]
    token = ["one"]
    reply = ["a"]

    def resolve(**kwargs):
        return control_ipc.ControlIpcClientEndpoint(
            "tcp", descriptor=control_ipc.ControlIpcDescriptor(1, "tcp", "127.0.0.1", port[0], instance[0], token[0])
        )

    def transport(endpoint):
        def respond(request):
            sent.append(request.headers["authorization"])
            return httpx.Response(200, headers={control_ipc.CONTROL_IPC_INSTANCE_HEADER: reply[0]}, json={})

        mock = httpx.MockTransport(respond)
        opened.append(mock)
        return mock

    closed = []

    async def close(mock):
        closed.append(mock)
        # Cleanup must not abort a replacement request or mask a stale reply.
        raise RuntimeError("close failed")

    monkeypatch.setattr(internal_client, "_platform_name", lambda: "nt")
    monkeypatch.setattr(control_ipc, "resolve_client_endpoint", resolve)
    monkeypatch.setattr(internal_client, "_async_transport", transport)
    monkeypatch.setattr(httpx.MockTransport, "aclose", close)

    async def exercise():
        await internal_client.turn_state("x")
        await internal_client.turn_state("x")
        assert len(opened) == 1
        instance[0] = reply[0] = "b"
        await internal_client.turn_state("x")
        assert closed == opened[:1] and len(opened) == 2
        token[0] = "two"
        await internal_client.turn_state("x")
        assert len(opened) == 3
        reply[0] = "a"
        with pytest.raises(internal_client.InternalServerUnavailable, match="stale instance"):
            await internal_client.turn_state("x")
        assert closed == opened
        reply[0] = "b"
        await internal_client.turn_state("x")
        assert len(opened) == 4
        port[0] += 1
        await internal_client.turn_state("x")
        assert len(opened) == 5

    asyncio.run(exercise())
    assert closed == opened
    assert sent == ["Bearer one"] * 3 + ["Bearer two"] * 4


def test_default_socket_path_honors_env_override(monkeypatch, tmp_path):
    target = tmp_path / "dispatch.sock"
    monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(target))

    assert internal_client.default_socket_path() == target


def test_health_identity_round_trip_includes_the_controller_runtime_id(socket_path):
    app = FastAPI()

    @app.get("/internal/health")
    async def _health():
        return {
            "ok": True,
            "service": "vibe-remote-internal",
            "version": 1,
            "desktop_runtime_id": "a" * 64,
        }

    sock = socket_path

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=fake_transport):
            return await internal_client.health_identity(socket_path=sock)

    assert asyncio.run(_go()) == {
        "ok": True,
        "service": "vibe-remote-internal",
        "version": 1,
        "desktop_runtime_id": "a" * 64,
    }


def test_health_identity_rejects_a_malformed_runtime_id(socket_path):
    app = FastAPI()

    @app.get("/internal/health")
    async def _health():
        return {
            "ok": True,
            "service": "vibe-remote-internal",
            "version": 1,
            "desktop_runtime_id": "not-a-sha256",
        }

    sock = socket_path

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=fake_transport):
            return await internal_client.health_identity(socket_path=sock)

    assert asyncio.run(_go()) is None


def test_health_identity_sync_uses_the_same_validated_contract(socket_path):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "service": "vibe-remote-internal",
                "version": 1,
                "desktop_runtime_id": "b" * 64,
            },
        )

    sock = socket_path
    with patch(
        "vibe.internal_client.httpx.HTTPTransport",
        return_value=httpx.MockTransport(handler),
    ):
        identity = internal_client.health_identity_sync(socket_path=sock)

    assert identity is not None
    assert identity["desktop_runtime_id"] == "b" * 64


def test_cancel_dispatch_round_trip(socket_path):
    """``cancel_dispatch`` should forward the session id to the
    controller's ``POST /internal/cancel/<session_id>`` endpoint and
    surface the JSON body verbatim so the UI can render it.
    """

    app = FastAPI()
    captured: dict = {}

    @app.post("/internal/cancel/{session_id}")
    async def _cancel(session_id: str):
        captured["session_id"] = session_id
        return {"ok": True, "session_id": session_id, "status": "cancel_requested"}

    sock = socket_path

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=fake_transport):
            return await internal_client.cancel_dispatch("ses_abc", socket_path=sock)

    result = asyncio.run(_go())
    assert captured["session_id"] == "ses_abc"
    assert result["status_code"] == 200
    assert result["body"] == {"ok": True, "session_id": "ses_abc", "status": "cancel_requested"}


def test_cancel_dispatch_forwards_exact_run_guard(socket_path):
    app = FastAPI()
    captured: dict = {}

    @app.post("/internal/cancel/{session_id}")
    async def _cancel(session_id: str, run_id: str | None = None):
        captured.update(session_id=session_id, run_id=run_id)
        return {"ok": True, "session_id": session_id, "status": "run_detached"}

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch(
            "vibe.internal_client.httpx.AsyncHTTPTransport",
            return_value=fake_transport,
        ):
            return await internal_client.cancel_dispatch(
                "ses_shared",
                run_id="run_exact",
                socket_path=socket_path,
            )

    result = asyncio.run(_go())

    assert captured == {"session_id": "ses_shared", "run_id": "run_exact"}
    assert result["status_code"] == 200
    assert result["body"]["status"] == "run_detached"


def test_cancel_dispatch_preserves_an_explicit_blank_run_guard(socket_path):
    app = FastAPI()
    captured: dict = {}

    @app.post("/internal/cancel/{session_id}")
    async def _cancel(session_id: str, run_id: str | None = None):
        captured.update(session_id=session_id, run_id=run_id)
        return {"ok": False, "code": "invalid_run_id"}

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch(
            "vibe.internal_client.httpx.AsyncHTTPTransport",
            return_value=fake_transport,
        ):
            return await internal_client.cancel_dispatch(
                "ses_shared",
                run_id="",
                socket_path=socket_path,
            )

    result = asyncio.run(_go())

    assert captured == {"session_id": "ses_shared", "run_id": ""}
    assert result["body"] == {"ok": False, "code": "invalid_run_id"}


def test_cancel_dispatch_missing_socket_raises_unavailable(tmp_path):
    sock = tmp_path / "missing.sock"
    with pytest.raises(internal_client.InternalServerUnavailable):
        asyncio.run(internal_client.cancel_dispatch("ses_x", socket_path=sock))


def test_dispatch_async_round_trip(tmp_path, socket_path):
    """``dispatch_async`` posts the payload to ``/internal/dispatch_async`` and
    surfaces the controller's status + body so the UI route can tell a started
    turn (202) from a concurrent-turn refusal (409)."""
    app = FastAPI()
    captured: dict = {}

    @app.post("/internal/dispatch_async")
    async def _async(payload: dict):
        captured["payload"] = payload
        return JSONResponse(status_code=202, content={"ok": True, "session_id": payload.get("session_id")})

    sock = socket_path

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=fake_transport):
            return await internal_client.dispatch_async(
                {"session_id": "ses_z", "text": "hi"}, socket_path=sock
            )

    result = asyncio.run(_go())
    assert captured["payload"] == {"session_id": "ses_z", "text": "hi"}
    assert result["status_code"] == 202
    assert result["body"] == {"ok": True, "session_id": "ses_z"}


def test_dispatch_async_missing_socket_raises_unavailable(tmp_path):
    sock = tmp_path / "missing.sock"
    with pytest.raises(internal_client.InternalServerUnavailable):
        asyncio.run(internal_client.dispatch_async({"session_id": "s", "text": "x"}, socket_path=sock))


def test_running_agents_ownership_snapshot_posts_bounded_candidates(socket_path):
    app = FastAPI()
    captured: dict = {}

    @app.post("/internal/running-agents/snapshot")
    async def _snapshot(payload: dict):
        captured.update(payload)
        return {
            "ok": True,
            "agents": [],
            "owned_run_ids": payload["run_ids"][:1],
        }

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch(
            "vibe.internal_client.httpx.AsyncHTTPTransport",
            return_value=fake_transport,
        ):
            return await internal_client.list_running_agents(
                run_ids=["run-a", "run-b"],
                socket_path=socket_path,
            )

    result = asyncio.run(_go())

    assert captured == {"run_ids": ["run-a", "run-b"]}
    assert result["status_code"] == 200
    assert result["body"]["owned_run_ids"] == ["run-a"]


def test_dispatch_async_read_timeout_reports_acceptance_unknown(socket_path):
    sock = socket_path

    class TimingOutClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _path, json):
            raise httpx.ReadTimeout("response deadline elapsed")

    with patch("vibe.internal_client.httpx.AsyncClient", return_value=TimingOutClient()):
        with pytest.raises(internal_client.InternalServerTimeout):
            asyncio.run(
                internal_client.dispatch_async(
                    {"session_id": "s", "text": "x"},
                    socket_path=sock,
                )
            )


def test_reconcile_platforms_round_trip(tmp_path, socket_path):
    app = FastAPI()
    calls: list[bool] = []

    @app.post("/internal/reconcile-platforms")
    async def _reconcile():
        calls.append(True)
        return {"ok": True, "rebuilt": ["slack"]}

    sock = socket_path

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=fake_transport):
            return await internal_client.reconcile_platforms(socket_path=sock)

    result = asyncio.run(_go())

    assert calls == [True]
    assert result["status_code"] == 200
    assert result["body"] == {"ok": True, "rebuilt": ["slack"]}


def test_reconcile_platforms_missing_socket_raises_unavailable(tmp_path):
    sock = tmp_path / "missing.sock"
    with pytest.raises(internal_client.InternalServerUnavailable):
        asyncio.run(internal_client.reconcile_platforms(socket_path=sock))


def test_invalidate_activity_streaming_round_trip(socket_path):
    app = FastAPI()
    calls: list[bool] = []

    @app.post("/internal/invalidate-activity-streaming")
    async def _invalidate():
        calls.append(True)
        return {"ok": True}

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=fake_transport):
            return await internal_client.invalidate_activity_streaming(socket_path=socket_path)

    result = asyncio.run(_go())

    assert calls == [True]
    assert result == {"status_code": 200, "body": {"ok": True}}


def test_reconcile_agent_backends_round_trip(tmp_path, socket_path):
    app = FastAPI()
    captured: dict = {}

    @app.post("/internal/reconcile-agent-backends")
    async def _reconcile(payload: dict):
        captured["payload"] = payload
        return {
            "ok": True,
            "backends": payload["backends"],
            "states": {backend: "restarted" for backend in payload["backends"]},
        }

    sock = socket_path

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=fake_transport):
            return await internal_client.reconcile_agent_backends(
                ["codex", "opencode"],
                socket_path=sock,
            )

    result = asyncio.run(_go())

    assert captured["payload"] == {"backends": ["codex", "opencode"]}
    assert result["status_code"] == 200
    assert result["body"]["states"] == {
        "codex": "restarted",
        "opencode": "restarted",
    }


def test_configured_reconcile_lost_reply_is_not_absent_service(socket_path):
    backend = "assistant-1234567890abcdef"

    def lost_reply(_request):
        raise httpx.ReadTimeout("receipt deadline")

    with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=httpx.MockTransport(lost_reply)):
        result = asyncio.run(internal_client.reconcile_agent_backends([backend], socket_path=socket_path))
    assert result == {"status_code": 502, "body": {"ok": False, "error": "backend_reconcile_unacknowledged"}}


def test_reconcile_agent_backends_missing_socket_raises_unavailable(tmp_path):
    sock = tmp_path / "missing.sock"
    with pytest.raises(internal_client.InternalServerUnavailable):
        asyncio.run(
            internal_client.reconcile_agent_backends(
                ["codex"],
                socket_path=sock,
            )
        )


def test_backend_auth_round_trip(socket_path):
    app = FastAPI()
    captured: dict = {}

    @app.post("/internal/backend-auth/test")
    async def _test(payload: dict):
        captured["payload"] = payload
        return {"ok": True, "excerpt": "hello"}

    sock = socket_path

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=fake_transport):
            return await internal_client.test_backend_auth(
                "codex",
                model="gpt-5.4-mini",
                socket_path=sock,
            )

    result = asyncio.run(_go())
    assert captured["payload"] == {"backend": "codex", "model": "gpt-5.4-mini"}
    assert result == {
        "status_code": 200,
        "body": {"ok": True, "excerpt": "hello"},
    }


def test_backend_auth_missing_socket_raises_unavailable(tmp_path):
    with pytest.raises(internal_client.InternalServerUnavailable):
        asyncio.run(
            internal_client.test_backend_auth(
                "claude",
                socket_path=tmp_path / "missing.sock",
            )
        )


def test_notify_vault_request_created_round_trip(tmp_path, socket_path):
    app = FastAPI()
    captured: dict = {}

    @app.post("/internal/vault/request-created")
    async def _notify(payload: dict):
        captured["payload"] = payload
        return {"ok": True, "queued": True}

    sock = socket_path

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=fake_transport):
            return await internal_client.notify_vault_request_created(
                {"id": "vrq_1", "status": "pending"}, socket_path=sock
            )

    result = asyncio.run(_go())
    assert captured["payload"] == {"request": {"id": "vrq_1", "status": "pending"}}
    assert result["status_code"] == 200
    assert result["body"] == {"ok": True, "queued": True}


def test_notify_vault_request_created_sync_round_trip(tmp_path, socket_path):
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"ok": True, "queued": True})

    sock = socket_path
    fake_transport = httpx.MockTransport(handler)
    with patch("vibe.internal_client.httpx.HTTPTransport", return_value=fake_transport):
        result = internal_client.notify_vault_request_created_sync(
            {"id": "vrq_1", "status": "pending"}, socket_path=sock
        )

    assert captured["path"] == "/internal/vault/request-created"
    assert captured["payload"] == {"request": {"id": "vrq_1", "status": "pending"}}
    assert result["status_code"] == 200
    assert result["body"] == {"ok": True, "queued": True}


def test_turn_state_os_error_raises_unavailable(monkeypatch, socket_path):
    """Socket files can exist on Docker Desktop bind mounts while connection
    operations raise platform ``OSError`` values (for example errno 95). The UI
    route must see the same unavailable signal as a missing socket and degrade
    instead of returning 500."""
    def unsupported(request):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(internal_client, "_async_transport", lambda _: httpx.MockTransport(unsupported))
    with pytest.raises(internal_client.InternalServerUnavailable, match="Operation not supported"):
        asyncio.run(internal_client.turn_state("ses_x", socket_path=socket_path))


@pytest.mark.parametrize(("failure", "expected"), [
    (httpx.RemoteProtocolError, internal_client.InternalServerUnavailable),
    (httpx.ReadError, internal_client.InternalServerUnavailable),
    (httpx.WriteError, internal_client.InternalServerUnavailable),
    (httpx.ConnectTimeout, internal_client.InternalServerUnavailable),
    (httpx.PoolTimeout, internal_client.InternalServerTimeout),
    (httpx.WriteTimeout, internal_client.InternalServerTimeout),
])
def test_turn_state_translates_transport_failures(socket_path, monkeypatch, failure, expected):
    def fail(request):
        raise failure("turn probe failed")

    monkeypatch.setattr(internal_client, "_async_transport", lambda _: httpx.MockTransport(fail))
    with pytest.raises(expected, match="turn probe failed") as caught:
        asyncio.run(internal_client.turn_state("ses_x", socket_path=socket_path))
    assert isinstance(caught.value.__cause__, failure)


def test_turn_state_uses_short_timeout(monkeypatch, socket_path):
    def slow(request):
        timeout = request.extensions["timeout"]
        if request.url.path == "/internal/health":
            assert timeout["connect"] == 1.0 and timeout["read"] == 2.0
            return httpx.Response(200, json={"ok": True, "service": "vibe-remote-internal", "version": 1})
        assert timeout["connect"] == 0.2 and timeout["read"] == 1.0
        raise httpx.ReadTimeout("slow internal turn-state")

    monkeypatch.setattr(internal_client, "_async_transport", lambda _: httpx.MockTransport(slow))

    async def exercise():
        # A previous health probe must not leave its longer deadline on the shared client.
        assert await internal_client.health_identity(socket_path)
        with pytest.raises(internal_client.InternalServerTimeout, match="slow internal turn-state"):
            await internal_client.turn_state("ses_x", socket_path=socket_path)

    asyncio.run(exercise())


def test_socket_verifier_accepts_umask_created_owner_only_mode(socket_path) -> None:
    os.chmod(socket_path, 0o700)

    assert internal_client._verified_socket_path(socket_path) == socket_path


def test_socket_verifier_skips_posix_mode_check_on_windows(monkeypatch, socket_path) -> None:
    os.chmod(socket_path, 0o644)
    monkeypatch.setattr(internal_client, "_CHECK_POSIX_SOCKET_MODE", False)

    assert internal_client._verified_socket_path(socket_path) == socket_path


def test_health_sync_rejects_a_stale_socket_path(socket_path) -> None:
    assert internal_client.health_sync(socket_path, timeout=0.05) is False


def test_health_sync_accepts_a_healthy_controller(socket_path) -> None:
    class HealthyClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, path):
            assert path == "/internal/health"
            return httpx.Response(200, json={"ok": True})

    with patch("vibe.internal_client.httpx.Client", return_value=HealthyClient()):
        assert internal_client.health_sync(socket_path, timeout=0.05) is True


def test_show_access_clients_round_trip(socket_path):
    app = FastAPI()
    captured: list[tuple[str, dict]] = []

    @app.post("/internal/show-access/settings-read")
    async def _read(payload: dict):
        captured.append(("read", payload))
        return {
            "show_access": {
                "page_id": payload["page_id"],
                "access_mode": "private",
                "share_id": "stable-link",
                "revision": 3,
                "normalized_emails": [],
            }
        }

    @app.post("/internal/show-access/apply")
    async def _apply(payload: dict):
        captured.append(("apply", payload))
        return {
            "status": "applied",
            "show_access": {
                "page_id": payload["page_id"],
                "access_mode": payload["target_access_mode"],
                "share_id": payload["target_share_id"],
                "revision": payload["expected_revision"] + 1,
                "normalized_emails": payload["target_emails"],
            },
        }

    read_payload = {"page_id": "ses-show-access"}
    apply_payload = {
        "page_id": "ses-show-access",
        "expected_revision": 3,
        "target_access_mode": "limited",
        "target_share_id": "stable-link",
        "target_emails": ["guest@example.com"],
    }

    async def _exercise():
        fake_transport = httpx.ASGITransport(app=app)
        with patch(
            "vibe.internal_client.httpx.AsyncHTTPTransport",
            return_value=fake_transport,
        ):
            loaded = await internal_client.show_access_settings_read(
                read_payload,
                socket_path=socket_path,
            )
            applied = await internal_client.show_access_apply(
                apply_payload,
                socket_path=socket_path,
            )
            return loaded, applied

    loaded, applied = asyncio.run(_exercise())

    assert loaded["status_code"] == 200
    assert loaded["body"]["show_access"]["page_id"] == "ses-show-access"
    assert applied == {
        "status_code": 200,
        "body": {
            "status": "applied",
            "show_access": {
                "page_id": "ses-show-access",
                "access_mode": "limited",
                "share_id": "stable-link",
                "revision": 4,
                "normalized_emails": ["guest@example.com"],
            },
        },
    }
    assert captured == [("read", read_payload), ("apply", apply_payload)]


@pytest.mark.parametrize(
    "operation",
    [
        lambda socket_path: internal_client.show_access_settings_read(
            {"page_id": "ses-show-access"},
            socket_path=socket_path,
        ),
        lambda socket_path: internal_client.show_access_apply(
            {
                "page_id": "ses-show-access",
                "expected_revision": 0,
                "target_access_mode": "private",
                "target_share_id": None,
                "target_emails": [],
            },
            socket_path=socket_path,
        ),
    ],
)
def test_show_access_clients_report_missing_controller_socket(tmp_path, operation):
    with pytest.raises(internal_client.InternalServerUnavailable):
        asyncio.run(operation(tmp_path / "missing.sock"))


def test_show_access_settings_read_reports_read_timeout(socket_path):
    class _TimingOutClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _path, json):
            raise httpx.ReadTimeout(f"timed out applying {json['page_id']}")

    with patch(
        "vibe.internal_client.httpx.AsyncClient",
        return_value=_TimingOutClient(),
    ):
        with pytest.raises(internal_client.InternalServerTimeout):
            asyncio.run(
                internal_client.show_access_settings_read(
                    {"page_id": "ses-show-access"},
                    socket_path=socket_path,
                )
            )


def test_show_access_apply_waits_for_a_definitive_controller_result(socket_path):
    captured: dict[str, httpx.Timeout] = {}

    class _Client:
        def __init__(self, **kwargs):
            captured["timeout"] = kwargs["timeout"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _path, json):
            return httpx.Response(
                200,
                json={
                    "status": "no_change",
                    "show_access": {
                        "page_id": json["page_id"],
                        "access_mode": "private",
                        "share_id": "stable-link",
                        "revision": json["expected_revision"],
                        "normalized_emails": [],
                    },
                },
            )

    with patch("vibe.internal_client.httpx.AsyncClient", _Client):
        result = asyncio.run(
            internal_client.show_access_apply(
                {
                    "page_id": "ses-show-access",
                    "expected_revision": 0,
                    "target_access_mode": "private",
                    "target_share_id": "stable-link",
                    "target_emails": [],
                },
                socket_path=socket_path,
            )
        )

    assert result["body"]["status"] == "no_change"
    assert captured["timeout"].connect == 1.0
    assert captured["timeout"].read is None


def test_backend_application_uses_verified_socket_and_real_projection(socket_path):
    from core.backend_restart import BackendRestartCoordinator
    from core.internal_server import create_app
    from tests.test_backend_restart import _AgentService, _controller
    from unittest.mock import AsyncMock

    service = _AgentService()
    service.agents = {"claude": object()}
    controller = _controller(service)
    controller.backend_restart_coordinator = BackendRestartCoordinator(controller, AsyncMock(), renew=AsyncMock())
    app = create_app(controller)

    async def run():
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=httpx.ASGITransport(app=app)):
            result = await internal_client.backend_application("claude", socket_path=socket_path)
            assert result["status_code"] == 200
            assert result["body"]["state"] == "applied"
            assert result["body"]["controller_pid"] == os.getpid()
            missing = await internal_client.backend_application("codex", socket_path=socket_path)
            assert missing["body"]["state"] == "unavailable"
            from config.v2_config import V2Config
            from config.v2_compat import to_app_config

            config = V2Config.default()
            config.agents.codex.enabled = False
            controller.config = to_app_config(config)
            disabled = await internal_client.backend_application("codex", socket_path=socket_path)
            assert disabled["body"]["state"] == "applied"
            assert disabled["body"]["disabled"] is True
            with pytest.raises(ValueError, match="unsupported_backend"):
                await internal_client.backend_application("other", socket_path=socket_path)

    asyncio.run(run())


def test_scope_session_hint_round_trip_through_the_controller_endpoint(socket_path):
    """The Web settings write asks the controller, which owns session semantics, about one scope."""
    from types import SimpleNamespace

    from core import internal_server
    from tests.test_internal_server import _build_controller_double

    asked: list[dict] = []

    def scope_needs_new_session(**kwargs):
        asked.append(kwargs)
        return kwargs["native_id"] == "flat-chat"

    controller = _build_controller_double()
    controller.settings_handler = SimpleNamespace(scope_needs_new_session=scope_needs_new_session)
    app = internal_server.create_app(controller)

    async def _go():
        fake_transport = httpx.ASGITransport(app=app)
        with patch("vibe.internal_client.httpx.AsyncHTTPTransport", return_value=fake_transport):
            return (
                await internal_client.scope_session_hint(
                    platform="telegram", scope="thread", native_id="flat-chat", thread_id="7", socket_path=socket_path,
                ),
                await internal_client.scope_session_hint(
                    platform="slack", scope="channel", native_id="C1", socket_path=socket_path,
                ),
            )

    assert asyncio.run(_go()) == (True, False)
    assert asked == [
        {"platform": "telegram", "kind": "thread", "native_id": "flat-chat", "thread_id": "7"},
        {"platform": "slack", "kind": "channel", "native_id": "C1", "thread_id": ""},
    ]
