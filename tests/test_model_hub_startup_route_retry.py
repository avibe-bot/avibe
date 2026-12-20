"""Tests for bounded startup-only retry on local engine route registration misses."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.classification import classify_outcome
import vibe.model_hub_runtime.client as client_module
from vibe.model_hub_runtime.client import EngineClient, EngineConnection
from vibe.model_hub_runtime.state import EngineStateStore, SourceRecord
from vibe.model_hub_runtime.supervisor import EngineSupervisor


class _FixtureInstaller:
    def __init__(self, binary: Path, install_dir: Path) -> None:
        self.binary = binary
        self.install_dir = install_dir

    def status(self) -> dict[str, Any]:
        return {
            "installed": True,
            "version": "v8.1.28",
            "install_dir": str(self.install_dir),
            "path": str(self.binary),
        }

    def contract_manifest(self) -> dict[str, Any]:
        return {
            "name": "cliproxyapi",
            "version": "v8.1.28",
            "source_sha": "f" * 40,
            "assets": [],
        }


def _cpa_unknown_provider(protocol: str, routed_model: str) -> dict[str, Any]:
    message = f"unknown provider for model {routed_model}"
    if protocol == "anthropic":
        return {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    return {
        "error": {
            "message": message,
            "type": "invalid_request_error",
            "code": "model_not_found",
            "param": "model",
        }
    }


def _source(*, protocol: str = "openai_chat", prefix: str = "source-gemini-oauth", model_id: str = "gemini-4-neon-high") -> SourceRecord:
    return SourceRecord(
        source_id="src_02875cb56390",
        vendor="gemini" if protocol == "openai_chat" else "anthropic",
        protocol=protocol,
        base_url="https://api.example.test/v1",
        credential_ref="cred_02875cb56390",
        allowed_origins=(),
        model_ids=(model_id,),
        prefix=prefix,
    )


def _start_loopback_engine(
    *,
    routed_model: str,
    other_model: str,
    register_after_model_polls: int | None = 2,
    protocol: str = "openai_chat",
    stream: bool = False,
    post_always_local_miss: bool = False,
    post_override: tuple[int, dict[str, Any]] | None = None,
    models_status_after_post: int | None = None,
) -> tuple[ThreadingHTTPServer, dict[str, Any]]:
    state: dict[str, Any] = {
        "registered": False,
        "ready": False,
        "post_models_polls": 0,
        "posts": [],
        "lock": threading.Lock(),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/v0/management/config":
                self._send_json(200, {"port": self.server.server_address[1]})
                return
            if self.path == "/v0/management/auth-files":
                self._send_json(200, {"files": [{"name": "antigravity-account.json", "disabled": False}]})
                return
            if self.path.startswith("/v0/management/auth-files/models"):
                # Grant already lists another model, so startup readiness passes
                # before the requested route is registered.
                self._send_json(200, {"models": [{"id": other_model.split("/", 1)[1]}]})
                return
            if self.path == "/v1/models":
                with state["lock"]:
                    models = [{"id": other_model}]
                    if state["ready"] and state["posts"]:
                        state["post_models_polls"] += 1
                        if models_status_after_post is not None:
                            status_code = models_status_after_post
                            models = None
                        else:
                            status_code = 200
                            if (
                                register_after_model_polls is not None
                                and state["post_models_polls"] >= register_after_model_polls
                            ):
                                state["registered"] = True
                    else:
                        status_code = 200
                    if models is not None and state["registered"]:
                        models.append({"id": routed_model})
                if status_code != 200:
                    self._send_json(status_code, {"error": "unauthorized"})
                    return
                assert models is not None
                self._send_json(200, {"object": "list", "data": models})
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            with state["lock"]:
                state["posts"].append((self.path, body))
                registered = state["registered"]
            if post_override is not None:
                status, payload = post_override
                self._send_json(status, payload)
                return
            if post_always_local_miss or not registered:
                self._send_json(400, _cpa_unknown_provider(protocol, routed_model))
                return
            if stream:
                if protocol == "anthropic":
                    chunks = (
                        b'event: content_block_delta\ndata: {"type":"content_block_delta"}\n\n'
                        b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
                    )
                else:
                    chunks = (
                        b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                        b"data: [DONE]\n\n"
                    )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(chunks)))
                self.end_headers()
                self.wfile.write(chunks)
                return
            if protocol == "anthropic":
                self._send_json(
                    200,
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "ok"}],
                        "stop_reason": "end_turn",
                    },
                )
            else:
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl_1",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "ok"},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state


def _spawn_tracked_sleeper(_argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        **kwargs,
    )


@pytest.mark.parametrize(
    ("protocol", "stream"),
    [
        ("openai_chat", True),
        ("anthropic", False),
    ],
    ids=["openai-chat-stream", "anthropic-buffered"],
)
def test_startup_local_route_miss_waits_for_exact_route_and_retries_once(
    tmp_path: Path,
    protocol: str,
    stream: bool,
) -> None:
    """When the engine reports ready before the requested route registers, wait briefly and retry once."""

    prefix = "source-gemini-oauth"
    model_id = "gemini-4-neon-high"
    routed_model = f"{prefix}/{model_id}"
    other_model = f"{prefix}/gemini-4-hydrogen-high"

    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=other_model,
        register_after_model_polls=2,
        protocol=protocol,
        stream=stream,
    )
    binary = tmp_path / "mock-engine"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    store = EngineStateStore(tmp_path / "state")
    store.write_oauth_auth_file("antigravity-account.json", {"type": "antigravity", "access_token": "oauth-fixture"})
    supervisor = EngineSupervisor(
        installer=_FixtureInstaller(binary, tmp_path / "versions" / "install-1"),
        state_store=store,
        process_factory=_spawn_tracked_sleeper,
        port_allocator=lambda: int(server.server_address[1]),
    )
    source = _source(protocol=protocol, prefix=prefix, model_id=model_id)
    transport_done_calls = 0

    def on_transport_done() -> None:
        nonlocal transport_done_calls
        transport_done_calls += 1

    try:
        client = supervisor.client()
        assert client.connection.ready_at is not None
        with state["lock"]:
            state["ready"] = True

        async def run() -> None:
            handle = await client.invoke(
                source,
                model_id,
                {"messages": [{"role": "user", "content": "hi"}]},
                stream=stream,
                request_protocol=protocol,
                on_transport_done=on_transport_done,
            )
            if handle.stream is not None:
                chunks = [chunk async for chunk in handle.stream]
                assert chunks
            outcome = await handle.outcome()
            decision = classify_outcome(outcome)
            assert outcome.kind is RawOutcomeKind.SUCCESS
            assert not outcome.local_model_unregistered
            assert decision.action == "return"

        asyncio.run(run())
        assert len(state["posts"]) == 2
        assert state["post_models_polls"] == 2
        assert transport_done_calls == 1
    finally:
        supervisor.stop()
        server.shutdown()
        server.server_close()


def test_startup_local_route_miss_is_bounded_and_never_retries_if_route_never_registers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the route never appears before the startup grace window ends, do not send a second POST."""

    monkeypatch.setattr(client_module, "MODEL_HUB_STARTUP_ROUTE_GRACE_SECONDS", 0.15)
    monkeypatch.setattr(client_module, "_STARTUP_ROUTE_POLL_INTERVAL_SECONDS", 0.02)

    prefix = "source-gemini-oauth"
    model_id = "missing-model"
    routed_model = f"{prefix}/{model_id}"
    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{prefix}/gemini-4-hydrogen-high",
        register_after_model_polls=None,
    )
    state["ready"] = True
    client = EngineClient(
        EngineConnection(
            f"http://127.0.0.1:{server.server_address[1]}",
            "management",
            "gateway",
            ready_at=time.monotonic(),
        )
    )
    try:
        started = time.monotonic()

        async def run() -> None:
            handle = await client.invoke(_source(prefix=prefix, model_id=model_id), model_id, {}, stream=False)
            outcome = await handle.outcome()
            assert outcome.kind is RawOutcomeKind.HTTP_ERROR
            assert outcome.http_status == 400
            assert outcome.local_model_unregistered
            assert outcome.error_code is None
            assert classify_outcome(outcome).reason == "model_unavailable"

        asyncio.run(run())
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert len(state["posts"]) == 1
        assert state["post_models_polls"] >= 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("ready_at_offset", [None, -10.0], ids=["no-ready-at", "past-startup-window"])
def test_steady_state_local_route_miss_does_not_poll_or_retry(ready_at_offset: float | None) -> None:
    """After the startup grace window (or without ready_at), local misses fail immediately with no poll."""

    prefix = "source-gemini-oauth"
    model_id = "gemini-4-neon-high"
    routed_model = f"{prefix}/{model_id}"
    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{prefix}/gemini-4-hydrogen-high",
        register_after_model_polls=1,
    )
    state["ready"] = True
    ready_at = None if ready_at_offset is None else time.monotonic() + ready_at_offset
    client = EngineClient(
        EngineConnection(
            f"http://127.0.0.1:{server.server_address[1]}",
            "management",
            "gateway",
            ready_at=ready_at,
        )
    )
    try:
        async def run() -> None:
            handle = await client.invoke(_source(prefix=prefix, model_id=model_id), model_id, {}, stream=False)
            outcome = await handle.outcome()
            assert outcome.local_model_unregistered
            assert outcome.http_status == 400

        asyncio.run(run())
        assert len(state["posts"]) == 1
        assert state["post_models_polls"] == 0
    finally:
        server.shutdown()
        server.server_close()


def test_real_provider_model_refusal_during_startup_window_is_never_retried() -> None:
    """An upstream model_not_found refusal during startup must never poll or retry."""

    prefix = "source-gemini-oauth"
    model_id = "gemini-4-neon-high"
    routed_model = f"{prefix}/{model_id}"
    upstream_refusal = {
        "error": {
            "message": f"The model `{model_id}` does not exist",
            "type": "invalid_request_error",
            "code": "model_not_found",
            "param": "model",
        }
    }
    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{prefix}/gemini-4-hydrogen-high",
        register_after_model_polls=1,
        post_override=(400, upstream_refusal),
    )
    state["ready"] = True
    state["registered"] = True
    client = EngineClient(
        EngineConnection(
            f"http://127.0.0.1:{server.server_address[1]}",
            "management",
            "gateway",
            ready_at=time.monotonic(),
        )
    )
    try:
        async def run() -> None:
            handle = await client.invoke(_source(prefix=prefix, model_id=model_id), model_id, {}, stream=False)
            outcome = await handle.outcome()
            assert outcome.kind is RawOutcomeKind.HTTP_ERROR
            assert outcome.http_status == 400
            assert not outcome.local_model_unregistered
            assert outcome.error_code == "model_not_found"
            assert classify_outcome(outcome).reason == "model_unavailable"

        asyncio.run(run())
        assert len(state["posts"]) == 1
        assert state["post_models_polls"] == 0
    finally:
        server.shutdown()
        server.server_close()


def test_startup_local_route_miss_retries_at_most_once_even_if_retry_misses() -> None:
    """A second local miss after the route appeared must terminate without looping."""

    prefix = "source-gemini-oauth"
    model_id = "gemini-4-neon-high"
    routed_model = f"{prefix}/{model_id}"
    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{prefix}/gemini-4-hydrogen-high",
        register_after_model_polls=1,
        post_always_local_miss=True,
    )
    state["ready"] = True
    client = EngineClient(
        EngineConnection(
            f"http://127.0.0.1:{server.server_address[1]}",
            "management",
            "gateway",
            ready_at=time.monotonic(),
        )
    )
    try:
        async def run() -> None:
            handle = await client.invoke(_source(prefix=prefix, model_id=model_id), model_id, {}, stream=False)
            outcome = await handle.outcome()
            assert outcome.kind is RawOutcomeKind.HTTP_ERROR
            assert outcome.http_status == 400
            assert outcome.local_model_unregistered

        asyncio.run(run())
        assert len(state["posts"]) == 2
        assert state["post_models_polls"] == 1
    finally:
        server.shutdown()
        server.server_close()


def test_startup_route_wait_stops_immediately_if_engine_disowns_key() -> None:
    """A 401/403/404 from /v1/models ends the startup wait immediately without burning the grace budget."""

    prefix = "source-gemini-oauth"
    model_id = "gemini-4-neon-high"
    routed_model = f"{prefix}/{model_id}"
    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{prefix}/gemini-4-hydrogen-high",
        register_after_model_polls=None,
        models_status_after_post=401,
    )
    state["ready"] = True
    client = EngineClient(
        EngineConnection(
            f"http://127.0.0.1:{server.server_address[1]}",
            "management",
            "gateway",
            ready_at=time.monotonic(),
        )
    )
    try:
        started = time.monotonic()

        async def run() -> None:
            handle = await client.invoke(_source(prefix=prefix, model_id=model_id), model_id, {}, stream=False)
            outcome = await handle.outcome()
            assert outcome.local_model_unregistered
            assert outcome.http_status == 400

        asyncio.run(run())
        assert time.monotonic() - started < 1.0
        assert len(state["posts"]) == 1
        assert state["post_models_polls"] == 1
    finally:
        server.shutdown()
        server.server_close()
