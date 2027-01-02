"""Tests for bounded startup-only retry on local engine route registration misses."""

from __future__ import annotations

import asyncio
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from core.handlers.model_hub.adapter import RawOutcomeKind, SourceBinding
from core.handlers.model_hub.classification import classify_outcome
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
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


class _RequestDict(dict):
    def __init__(self, *args: Any, protocol: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.protocol = protocol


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


def _source(
    *,
    protocol: str = "openai_chat",
    prefix: str = "source-gemini-oauth",
    model_id: str = "gemini-4-neon-high",
) -> SourceRecord:
    vendor = {
        "anthropic": "anthropic",
        "openai_responses": "openai",
        "google": "gemini",
        "openai_images": "openai",
    }.get(protocol, "gemini")
    return SourceRecord(
        source_id="src_02875cb56390",
        vendor=vendor,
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
    post_headers: dict[str, str] | None = None,
    models_status_after_post: int | None = None,
    models_oversized_after_post: bool = False,
    on_models_poll: Any = None,
    on_post: Any = None,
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

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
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
                is_after_post = False
                with state["lock"]:
                    models = [{"id": other_model}]
                    if state["ready"] and state["posts"]:
                        is_after_post = True
                        state["post_models_polls"] += 1
                        poll_index = state["post_models_polls"]
                        if models_status_after_post is not None:
                            status_code = models_status_after_post
                            models = None
                        else:
                            status_code = 200
                            if (
                                register_after_model_polls is not None
                                and poll_index >= register_after_model_polls
                            ):
                                state["registered"] = True
                    else:
                        status_code = 200
                        poll_index = 0
                if is_after_post and on_models_poll is not None:
                    on_models_poll(poll_index, state)
                with state["lock"]:
                    if models is not None and state["registered"]:
                        models.append({"id": routed_model})
                if status_code != 200:
                    self._send_json(status_code, {"error": "unauthorized"})
                    return
                if is_after_post and models_oversized_after_post:
                    oversized = b'{"object":"list","data":[{"id":"' + b"x" * (client_module._REGISTERED_MODEL_LIST_MAX_BYTES + 128) + b'"}]}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(oversized)))
                    self.end_headers()
                    try:
                        self.wfile.write(oversized)
                    except OSError:
                        pass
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
                post_index = len(state["posts"])
                registered = state["registered"]
            if on_post is not None:
                on_post(post_index, state)
            if post_override is not None:
                status, payload = post_override
                self._send_json(status, payload, post_headers)
                return
            if post_always_local_miss or not registered:
                self._send_json(400, _cpa_unknown_provider(protocol, routed_model), post_headers)
                return
            if stream:
                if protocol == "anthropic":
                    chunks = (
                        b'event: content_block_delta\ndata: {"type":"content_block_delta"}\n\n'
                        b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
                    )
                elif protocol == "openai_responses":
                    chunks = (
                        b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta"}\n\n'
                        b'event: response.completed\ndata: {"type":"response.completed","sequence_number":2}\n\n'
                    )
                elif protocol == "google":
                    chunks = (
                        b'data: {"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}\n\n'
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
            elif protocol == "openai_responses":
                self._send_json(
                    200,
                    {
                        "id": "resp_1",
                        "object": "response",
                        "status": "completed",
                        "output": [],
                    },
                )
            elif protocol == "google":
                self._send_json(
                    200,
                    {
                        "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
                    },
                )
            elif protocol == "openai_images":
                self._send_json(
                    200,
                    {
                        "created": 1,
                        "data": [{"b64_json": "AAAA"}],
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
        ("openai_responses", True),
        ("google", False),
        ("openai_images", False),
    ],
    ids=[
        "openai-chat-stream",
        "anthropic-buffered",
        "openai-responses-stream",
        "google-buffered",
        "openai-images-buffered",
    ],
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
                {"prompt": "hi"} if protocol == "openai_images" else {"messages": [{"role": "user", "content": "hi"}]},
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
        post_headers={"Retry-After": "60", "x-request-id": "req-attempt-1"},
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
            assert outcome.retry_after == "60"
            assert outcome.response_correlation_ids == (("x-request-id", "req-attempt-1"),)
            assert outcome.response_received_at is not None
            assert classify_outcome(outcome).reason == "network"

        asyncio.run(run())
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert len(state["posts"]) == 1
        assert state["post_models_polls"] >= 1
    finally:
        server.shutdown()
        server.server_close()


def test_startup_retry_does_not_fire_if_grace_deadline_elapses_during_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the grace deadline elapses before the poll finishes, never send a retry POST."""

    monkeypatch.setattr(client_module, "MODEL_HUB_STARTUP_ROUTE_GRACE_SECONDS", 0.12)
    monkeypatch.setattr(client_module, "_STARTUP_ROUTE_POLL_INTERVAL_SECONDS", 0.02)

    original_contains = client_module._model_list_contains

    def delayed_contains(raw: bytes, routed_model: str, deadline: float) -> bool:
        time.sleep(0.16)
        return original_contains(raw, routed_model, deadline)

    monkeypatch.setattr(client_module, "_model_list_contains", delayed_contains)

    prefix = "source-gemini-oauth"
    model_id = "gemini-4-neon-high"
    routed_model = f"{prefix}/{model_id}"
    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{prefix}/gemini-4-hydrogen-high",
        register_after_model_polls=1,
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
            assert outcome.local_model_unregistered
            assert outcome.http_status == 400

        asyncio.run(run())
        assert len(state["posts"]) == 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("ready_at_offset,starting", [(None, False), (-10.0, True), (-601.0, False)],
                         ids=["no-ready-at", "past-startup-window", "long-past-it"])
def test_steady_state_local_route_miss_does_not_poll_or_retry(ready_at_offset: float | None, starting: bool) -> None:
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
            assert outcome.engine_still_starting is starting  # A sign-in may still be renewing. Later the model is missing.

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


def test_startup_route_wait_contains_oversized_and_oserror_witness_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Oversized /v1/models or witness OSError must never turn Attempt 1's local 400 into engine_down."""

    monkeypatch.setattr(client_module, "MODEL_HUB_STARTUP_ROUTE_GRACE_SECONDS", 0.12)
    monkeypatch.setattr(client_module, "_STARTUP_ROUTE_POLL_INTERVAL_SECONDS", 0.02)

    prefix = "source-gemini-oauth"
    model_id = "gemini-4-neon-high"
    routed_model = f"{prefix}/{model_id}"
    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{prefix}/gemini-4-hydrogen-high",
        register_after_model_polls=None,
        post_headers={"Retry-After": "45"},
        models_oversized_after_post=True,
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
            assert outcome.error_code is None
            assert outcome.retry_after == "45"

        asyncio.run(run())
        assert len(state["posts"]) == 1
    finally:
        server.shutdown()
        server.server_close()

    # Also verify OSError inside the witness reader is contained cleanly.
    server2, state2 = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{prefix}/gemini-4-hydrogen-high",
        register_after_model_polls=1,
        post_headers={"Retry-After": "30"},
    )
    state2["ready"] = True

    async def fail_oserror(_content: Any, *, max_bytes: int) -> bytes:
        raise OSError(errno.ENOSPC, "no space left on device")

    monkeypatch.setattr(client_module, "_read_bounded_bytes", fail_oserror)
    client2 = EngineClient(
        EngineConnection(
            f"http://127.0.0.1:{server2.server_address[1]}",
            "management",
            "gateway",
            ready_at=time.monotonic(),
        )
    )
    try:
        async def run2() -> None:
            handle = await client2.invoke(_source(prefix=prefix, model_id=model_id), model_id, {}, stream=False)
            outcome = await handle.outcome()
            assert outcome.kind is RawOutcomeKind.HTTP_ERROR
            assert outcome.http_status == 400
            assert outcome.local_model_unregistered
            assert outcome.error_code is None
            assert outcome.retry_after == "30"

        asyncio.run(run2())
        assert len(state2["posts"]) == 1
    finally:
        server2.shutdown()
        server2.server_close()


class _AdapterStubSupervisor:
    def __init__(self, origin: str, *, ready_at: float) -> None:
        self.connection = EngineConnection(origin, "fixture-management", "fixture-gateway", ready_at=ready_at)
        self.recheck_calls = 0
        self.reload_calls = 0
        self._bindings = object()

    def client(self) -> EngineClient:
        return EngineClient(self.connection)

    def registry_bindings(self) -> object:
        return self._bindings

    def reload_config_if_running(self, _previous: Any = None) -> None:
        self.reload_calls += 1
        self._bindings = object()

    def recheck_engine(self) -> None:
        self.recheck_calls += 1


def test_sync_sources_during_startup_poll_invalidates_retry(tmp_path: Path) -> None:
    """A sync_sources that changes credentials/origins while polling must prevent Attempt 2."""

    store = EngineStateStore(tmp_path / "state")
    cred1 = store.store_api_key("key-1", base_url="https://api.example.test/v1")
    cred2 = store.store_api_key("key-2", base_url="https://api.example.test/v1")
    model_id = "gemini-4-neon-high"
    binding_initial = SourceBinding(
        source_id="src_syncrace01",
        vendor="custom",
        protocol="openai_chat",
        base_url="https://api.example.test/v1",
        credential_ref=cred1,
        allowed_origins=("opencode",),
        model_ids=(model_id,),
    )
    store.sync_sources((binding_initial,))
    saved = store.get_source("src_syncrace01")
    assert saved is not None
    routed_model = f"{saved.prefix}/{model_id}"

    poll_seen = threading.Event()
    release_poll = threading.Event()

    def on_models_poll(poll_index: int, state: dict[str, Any]) -> None:
        if poll_index == 1:
            poll_seen.set()
            assert release_poll.wait(5.0)
            with state["lock"]:
                state["registered"] = True

    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{saved.prefix}/other-model",
        register_after_model_polls=None,
        on_models_poll=on_models_poll,
    )
    state["ready"] = True
    supervisor = _AdapterStubSupervisor(f"http://127.0.0.1:{server.server_address[1]}", ready_at=time.monotonic())
    adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
    try:
        async def run() -> None:
            invoke_task = asyncio.create_task(
                adapter.invoke("src_syncrace01", model_id, _RequestDict(protocol="openai_chat"), False, "opencode")
            )
            await asyncio.to_thread(poll_seen.wait, 5.0)
            assert poll_seen.is_set()
            # While the invoke is polling /v1/models, sync_sources replaces the
            # credential and excludes opencode under the same prefix/model.
            binding_updated = SourceBinding(
                source_id="src_syncrace01",
                vendor="custom",
                protocol="openai_chat",
                base_url="https://api.example.test/v1",
                credential_ref=cred2,
                allowed_origins=("vibey",),
                model_ids=(model_id,),
            )
            await adapter.sync_sources((binding_updated,))
            assert supervisor.reload_calls == 1
            release_poll.set()
            handle = await invoke_task
            outcome = await handle.outcome()
            assert outcome.local_model_unregistered
            assert outcome.http_status == 400
            assert adapter._unsent_requests == 0
            assert adapter._active_transports == 0

        asyncio.run(run())
        assert len(state["posts"]) == 1
    finally:
        release_poll.set()
        server.shutdown()
        server.server_close()


def test_startup_route_disown_triggers_supervisor_recheck_for_next_admission(tmp_path: Path) -> None:
    """A 401/403/404 from /v1/models ends the startup wait immediately and invalidates cached health."""

    store = EngineStateStore(tmp_path / "state")
    cred = store.store_api_key("key-1", base_url="https://api.example.test/v1")
    model_id = "gemini-4-neon-high"
    store.sync_sources(
        (
            SourceBinding(
                source_id="src_disown0001",
                vendor="custom",
                protocol="openai_chat",
                base_url="https://api.example.test/v1",
                credential_ref=cred,
                allowed_origins=("vibey",),
                model_ids=(model_id,),
            ),
        )
    )
    saved = store.get_source("src_disown0001")
    assert saved is not None
    routed_model = f"{saved.prefix}/{model_id}"

    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{saved.prefix}/other-model",
        register_after_model_polls=None,
        models_status_after_post=401,
    )
    state["ready"] = True
    supervisor = _AdapterStubSupervisor(f"http://127.0.0.1:{server.server_address[1]}", ready_at=time.monotonic())
    adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
    try:
        started = time.monotonic()

        async def run() -> None:
            handle = await adapter.invoke(
                "src_disown0001", model_id, _RequestDict(protocol="openai_chat"), False, "vibey"
            )
            outcome = await handle.outcome()
            assert handle.engine_disowned
            assert outcome.local_model_unregistered
            assert outcome.http_status == 400
            assert supervisor.recheck_calls == 1

        asyncio.run(run())
        assert time.monotonic() - started < 1.0
        assert len(state["posts"]) == 1
        assert state["post_models_polls"] == 1
    finally:
        server.shutdown()
        server.server_close()


def test_startup_route_wait_honors_owner_cancellation_and_cleans_up() -> None:
    """Cancelling an invoke while waiting for startup registration stops immediately without retrying."""

    prefix = "source-gemini-oauth"
    model_id = "gemini-4-neon-high"
    routed_model = f"{prefix}/{model_id}"
    poll_started = threading.Event()
    release_poll = threading.Event()

    def on_models_poll(_poll_index: int, _state: dict[str, Any]) -> None:
        poll_started.set()
        release_poll.wait(5.0)

    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{prefix}/other-model",
        register_after_model_polls=1,
        on_models_poll=on_models_poll,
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
    transport_done = 0

    def on_done() -> None:
        nonlocal transport_done
        transport_done += 1

    try:
        async def run() -> None:
            task = asyncio.create_task(
                client.invoke(
                    _source(prefix=prefix, model_id=model_id),
                    model_id,
                    {},
                    stream=False,
                    on_transport_done=on_done,
                )
            )
            await asyncio.to_thread(poll_started.wait, 5.0)
            assert poll_started.is_set()
            task.cancel()
            release_poll.set()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(run())
        assert len(state["posts"]) == 1
        assert transport_done == 1
    finally:
        release_poll.set()
        server.shutdown()
        server.server_close()


def test_queued_sync_sources_during_admission_and_unknown_bindings_invalidate_retry(
    tmp_path: Path,
) -> None:
    """A sync queued while invoke holds _routing_lock, or unavailable registry_bindings(), must invalidate retry."""

    store = EngineStateStore(tmp_path / "state")
    cred1 = store.store_api_key("key-1", base_url="https://api.example.test/v1")
    cred2 = store.store_api_key("key-2", base_url="https://api.example.test/v1")
    model_id = "gemini-4-neon-high"
    binding_initial = SourceBinding(
        source_id="src_syncrace02",
        vendor="custom",
        protocol="openai_chat",
        base_url="https://api.example.test/v1",
        credential_ref=cred1,
        allowed_origins=("opencode",),
        model_ids=(model_id,),
    )
    store.sync_sources((binding_initial,))
    saved = store.get_source("src_syncrace02")
    assert saved is not None
    routed_model = f"{saved.prefix}/{model_id}"

    get_source_entered = threading.Event()
    release_get_source = threading.Event()
    poll_seen = threading.Event()
    release_poll = threading.Event()
    original_get_source = store.get_source

    def blocking_get_source(source_id: str):
        get_source_entered.set()
        assert release_get_source.wait(5.0)
        return original_get_source(source_id)

    store.get_source = blocking_get_source  # type: ignore[method-assign]

    def on_models_poll(poll_index: int, state: dict[str, Any]) -> None:
        if poll_index == 1:
            poll_seen.set()
            assert release_poll.wait(5.0)
            with state["lock"]:
                state["registered"] = True

    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{saved.prefix}/other-model",
        register_after_model_polls=None,
        on_models_poll=on_models_poll,
    )
    state["ready"] = True
    supervisor = _AdapterStubSupervisor(f"http://127.0.0.1:{server.server_address[1]}", ready_at=time.monotonic())
    # Simulate a momentarily busy supervisor returning None for registry_bindings().
    supervisor._bindings = None
    adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
    try:
        async def run() -> None:
            invoke_task = asyncio.create_task(
                adapter.invoke("src_syncrace02", model_id, _RequestDict(protocol="openai_chat"), False, "opencode")
            )
            await asyncio.to_thread(get_source_entered.wait, 5.0)
            assert get_source_entered.is_set()
            binding_updated = SourceBinding(
                source_id="src_syncrace02",
                vendor="custom",
                protocol="openai_chat",
                base_url="https://api.example.test/v1",
                credential_ref=cred2,
                allowed_origins=("vibey",),
                model_ids=(model_id,),
            )
            # Queue sync_sources while invoke still holds _routing_lock in get_source.
            sync_task = asyncio.create_task(adapter.sync_sources((binding_updated,)))
            await asyncio.sleep(0.02)
            release_get_source.set()
            await asyncio.to_thread(poll_seen.wait, 5.0)
            await sync_task
            release_poll.set()
            handle = await invoke_task
            outcome = await handle.outcome()
            assert outcome.local_model_unregistered
            assert outcome.http_status == 400
            assert adapter._unsent_requests == 0

        asyncio.run(run())
        assert len(state["posts"]) == 1
    finally:
        release_get_source.set()
        release_poll.set()
        server.shutdown()
        server.server_close()


def test_startup_route_wait_returns_promptly_on_slow_parse_and_consumes_request_sent_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled parse worker must not stretch return past grace, and on_request_sent fires once per POST."""

    monkeypatch.setattr(client_module, "MODEL_HUB_STARTUP_ROUTE_GRACE_SECONDS", 0.12)
    monkeypatch.setattr(client_module, "_STARTUP_ROUTE_POLL_INTERVAL_SECONDS", 0.02)

    worker_release = threading.Event()

    def stalled_contains(_raw: bytes, _routed_model: str, _deadline: float) -> bool:
        worker_release.wait(1.0)
        return True

    monkeypatch.setattr(client_module, "_model_list_contains", stalled_contains)

    prefix = "source-gemini-oauth"
    model_id = "gemini-4-neon-high"
    routed_model = f"{prefix}/{model_id}"
    server, state = _start_loopback_engine(
        routed_model=routed_model,
        other_model=f"{prefix}/other-model",
        register_after_model_polls=1,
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
    sent_calls = 0

    def on_request_sent() -> None:
        nonlocal sent_calls
        sent_calls += 1

    try:
        elapsed_holder: list[float] = []

        async def run() -> None:
            started = time.monotonic()
            handle = await client.invoke(
                _source(prefix=prefix, model_id=model_id),
                model_id,
                {"messages": [{"role": "user", "content": "hi"}]},
                stream=False,
                on_request_sent=on_request_sent,
            )
            outcome = await handle.outcome()
            elapsed_holder.append(time.monotonic() - started)
            worker_release.set()
            assert outcome.local_model_unregistered
            assert outcome.http_status == 400

        asyncio.run(run())
        assert elapsed_holder[0] < 0.35
        assert len(state["posts"]) == 1
        assert sent_calls == 1
    finally:
        worker_release.set()
        server.shutdown()
        server.server_close()
