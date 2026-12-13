"""Real-engine loopback regressions for Vibey native Responses continuation.

Each case runs the real Model Hub engine binary pinned by
``VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH`` against a synthetic loopback Responses
peer (HTTP SSE + WebSocket, no compression) through Avibe's real
``EngineSupervisor``, ``CLIProxyEngineAdapter``, ``ModelHubTurnGateway``,
``ModelHubRuntimeRouter``, ``OpenAIResponsesAdapter(gateway=True)``, and SQLite
Turn/Delivery authorities.

Native Responses stays default OFF everywhere: only cases exercising the opt-in
path create ``enable-responses-continuation`` inside their per-test isolated
state directory. Cases skip (never fail) when
``VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH`` is unset or does not exist.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import urlparse
from urllib.request import url2pathname

from aiohttp import WSMsgType, web
import pytest

from config.paths import get_state_dir
from core.agent_core.ai import openai_responses as response_adapter
from core.agent_core.ai import responses_native
from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import Done, ProviderError, ThreadObservation
from core.agent_core.messages import AssistantMessage, Origin, TextBlock, UserMessage
from core.handlers.model_hub.native_refusal import NativeRefusal
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.vibey.models import selection_from_hop
from storage.agent_transcript import SQLiteTranscriptStore
from tests.agent_core.ai.test_provider_adapters import _events, _request
from tests.e2e.test_model_hub_runtime import _local_engine_manifest
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_native_responses_gateway import accept, claim, launch, resolved_launch, settle
from tests.test_vibey_agent import engine  # noqa: F401 - pytest fixture
from vibe.model_hub_runtime import native_responses_wire as wire
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.client import EngineClient
from vibe.model_hub_runtime.installer import EngineRuntimeManager
from vibe.model_hub_runtime.state import EngineStateStore
from vibe.model_hub_runtime.supervisor import EngineSupervisor


pytestmark = pytest.mark.e2e_model_hub

PRIMARY_SRC = "src_native001"
BACKUP_SRC = "src_backup002"
MODEL = "shared-model"
KEY_PRIMARY = "synthetic-only-key-A"
KEY_PRIMARY_ROTATED = "synthetic-only-key-A2"
KEY_BACKUP = "synthetic-only-key-B"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _responses_events(n: int, *, text: str = "violet") -> list[dict]:
    rid = f"resp_{n}"
    mid = f"msg_{n}"
    item = {"id": mid, "type": "message", "role": "assistant", "content": [], "status": "in_progress"}
    response = {"id": rid, "status": "in_progress", "output": []}
    done_item = {
        **item,
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    return [
        {"type": "response.created", "response": response},
        {"type": "response.output_item.added", "output_index": 0, "item": item},
        {
            "type": "response.output_text.delta",
            "output_index": 0,
            "content_index": 0,
            "item_id": mid,
            "delta": text,
        },
        {"type": "response.output_item.done", "output_index": 0, "item": done_item},
        {
            "type": "response.completed",
            "response": {
                **response,
                "status": "completed",
                "output": [done_item],
                "usage": {"input_tokens": 4, "output_tokens": 1},
            },
        },
    ]


def _sse_body(events: list[dict]) -> bytes:
    return b"".join(
        b"event: " + event["type"].encode() + b"\ndata: " + json.dumps(event, separators=(",", ":")).encode() + b"\n\n"
        for event in events
    )


def _input_texts(items: list[dict]) -> list[str]:
    return [part["text"] for item in items for part in item.get("content", []) if isinstance(part, dict) and "text" in part]


def _prepare_offline_engine_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> EngineRuntimeManager:
    manifest_path = Path(_local_engine_manifest())
    # Clear manifest override env vars before constructing EngineRuntimeManager so
    # lifecycle_enabled stays True (native Responses requires a managed generation).
    monkeypatch.delenv("VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH", raising=False)
    monkeypatch.delenv("VIBE_MODEL_HUB_ENGINE_MANIFEST_URL", raising=False)
    manager = EngineRuntimeManager(runtime_dir=tmp_path / "runtime", offline=True)
    manager.spec = replace(manager.spec, manifest_resource=str(manifest_path))
    assert manager.lifecycle_enabled
    manifest = manager.bundled_manifest()
    if manifest is None:
        pytest.fail(f"could not parse offline engine manifest: {manifest_path}")
    archive = manager._manifest_archive_for_platform(manifest)
    if archive is None:
        pytest.skip(f"engine manifest has no asset for {manager.host_platform()}")
    cached = manager.runtime_dir / "downloads" / manager._archive_cache_name(archive)
    if not cached.is_file():
        parsed = urlparse(archive.url)
        if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"} or parsed.query or parsed.fragment:
            pytest.skip(
                "VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH must reference a local file:// archive for offline E2E"
            )
        source_archive = Path(url2pathname(parsed.path))
        if not source_archive.is_file():
            pytest.skip(f"local engine archive does not exist: {source_archive}")
        if archive.size is not None:
            assert source_archive.stat().st_size == archive.size
        assert _sha256(source_archive) == archive.sha256
        cached.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_archive, cached)
    return manager


def _spawn_engine(args, **kwargs):
    if sys.platform == "darwin":
        args = [
            "/usr/bin/sandbox-exec",
            "-p",
            '(version 1)(allow default)(deny network-outbound (remote ip "*:*"))'
            '(allow network-outbound (remote ip "localhost:*"))',
            *args,
        ]
    return subprocess.Popen(args, **kwargs)


@asynccontextmanager
async def _native_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_id: str,
    enabled: bool = True,
    with_backup: bool = False,
    oauth: bool = False,
    peer_mode: str = "ok",
):
    """Run the real engine against a synthetic loopback Responses peer."""
    if hasattr(os, "geteuid"):
        assert os.geteuid() != 0, "native Responses E2E must not run as root"
    monkeypatch.setattr("vibe.model_hub_runtime.state.system_secrets.live_sealing_enabled", lambda: False)
    manager = _prepare_offline_engine_manager(tmp_path, monkeypatch)
    responses_native.forget(session_id)

    record: dict = {
        "provider": [],
        "upgrades": [],
        "ws_upgrade_attempts": [],
        "dials": [],
        "engine_tx": [],
        "engine_rx": [],
        "ordinary": [],
        "turns": [],
    }

    def captured(req: web.Request, raw: bytes, kind: str) -> int:
        body = json.loads(raw)
        record["provider"].append(
            {
                "kind": kind,
                "path": req.raw_path,
                "method": req.method,
                "authorization": req.headers.get("Authorization"),
                "length": len(raw),
                "model": body.get("model"),
                "parent": body.get("previous_response_id"),
                "input": body["input"],
            }
        )
        return len(record["provider"])

    async def peer(req: web.Request) -> web.StreamResponse:
        if req.method == "POST":
            n = captured(req, await req.read(), "http")
            return web.Response(content_type="text/event-stream", body=_sse_body(_responses_events(n)))
        record["ws_upgrade_attempts"].append(
            {"path": req.raw_path, "authorization": req.headers.get("Authorization")}
        )
        if peer_mode == "reject_ws_upgrade_426":
            return web.Response(status=426, text="Upgrade Required")
        ws = web.WebSocketResponse(compress=False)
        await ws.prepare(req)
        record["upgrades"].append(req.raw_path)
        async for message in ws:
            assert message.type == WSMsgType.TEXT
            n = captured(req, message.data.encode("utf-8"), "ws")
            if peer_mode == "abort_on_2" and n == 2:
                assert req.transport is not None
                req.transport.abort()
                break
            if peer_mode == "previous_response_not_found_on_2" and n == 2:
                await ws.send_json(
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "code": "previous_response_not_found",
                            "param": "previous_response_id",
                            "message": "Previous response not found",
                        },
                    }
                )
                await ws.close(code=1008)
                break
            if peer_mode == "upstream_429_after_partial":
                rid = f"resp_{n}"
                mid = f"msg_{n}"
                item = {"id": mid, "type": "message", "role": "assistant", "content": [], "status": "in_progress"}
                await ws.send_json({"type": "response.created", "response": {"id": rid, "status": "in_progress", "output": []}})
                await ws.send_json({"type": "response.output_item.added", "output_index": 0, "item": item})
                await ws.send_json(
                    {
                        "type": "response.output_text.delta",
                        "output_index": 0,
                        "content_index": 0,
                        "item_id": mid,
                        "delta": "partial answer",
                    }
                )
                await ws.send_json(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": rid,
                            "status": "failed",
                            "error": {
                                "type": "rate_limit_error",
                                "code": "rate_limit_exceeded",
                                "status_code": 429,
                                "message": "synthetic-upstream-secret-detail",
                            },
                        },
                    }
                )
                break
            for event in _responses_events(n):
                await ws.send_json(event)
        return ws

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", peer)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    base_url = f"http://127.0.0.1:{port}/v1"

    gateway: ModelHubTurnGateway | None = None
    supervisor: EngineSupervisor | None = None
    client: OpenAIResponsesAdapter | None = None
    try:
        marker = get_state_dir() / "enable-responses-continuation"
        if marker.exists():
            marker.unlink()
        if enabled:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()

        store = EngineStateStore(tmp_path / "engine-state")
        primary = _source(PRIMARY_SRC, "Primary fixture")
        if oauth:
            primary.kind = "subscription"
            primary.vendor = "codex"
            primary.base_url = None
            primary.billing = "monthly"
            primary.credential_ref = store.bind_oauth_credential(PRIMARY_SRC, "codex", "codex-fixture.json")
        else:
            primary.base_url = base_url
            primary.credential_ref = store.store_api_key(
                KEY_PRIMARY, vendor="openai", protocol="openai_responses", base_url=base_url
            )
        sources = [primary]
        if with_backup:
            backup = _source(BACKUP_SRC, "Backup fixture")
            backup.base_url = base_url
            backup.credential_ref = store.store_api_key(
                KEY_BACKUP, vendor="openai", protocol="openai_responses", base_url=base_url
            )
            sources.append(backup)

        service = _vibey_service(tmp_path, sources)
        supervisor = EngineSupervisor(installer=manager, state_store=store, process_factory=_spawn_engine)
        assert supervisor.native_responses_opted_in is enabled
        adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
        service.adapter = adapter
        await service._ensure_engine_synced()
        await adapter.ensure_installed()
        await asyncio.to_thread(supervisor.ensure_running)
        assert supervisor.native_responses_enabled is enabled

        def traced_socket(sock):
            class Tap:
                def __getattr__(self, key):
                    return getattr(sock, key)

                async def send(self, raw, *args, **kwargs):
                    value = json.loads(raw)
                    record["engine_tx"].append(
                        {
                            "type": value.get("type"),
                            "model": value.get("model"),
                            "previous": value.get("previous_response_id"),
                        }
                    )
                    return await sock.send(raw, *args, **kwargs)

                async def recv(self, *args, **kwargs):
                    raw = await sock.recv(*args, **kwargs)
                    value = json.loads(raw)
                    record["engine_rx"].append(
                        {
                            key: value[key]
                            for key in (
                                "type",
                                "disposition",
                                "capability",
                                "response_id",
                                "auth_index",
                                "generation",
                                "frame_bytes",
                                "model",
                                "status",
                                "code",
                                "message",
                            )
                            if key in value
                        }
                    )
                    return raw

            return Tap()

        orig_dial = wire.dial

        async def traced_dial(route):
            record["dials"].append({"source": route.source, "model": route.routed_model})
            return traced_socket(await orig_dial(route))

        monkeypatch.setattr(wire, "dial", traced_dial)

        orig_invoke = EngineClient.invoke

        async def traced_invoke(self, *args, **kwargs):
            record["ordinary"].append(
                {
                    "source": args[0].source_id,
                    "prefix": args[0].prefix,
                    "model": args[1],
                    "canonical_input": args[2]["input"],
                }
            )
            return await orig_invoke(self, *args, **kwargs)

        monkeypatch.setattr(EngineClient, "invoke", traced_invoke)

        orig_wire_request = response_adapter.wire_request

        def capture_request(*args, **kwargs):
            rendered = orig_wire_request(*args, **kwargs)
            if record["turns"]:
                record["turns"][-1]["canonical_input"] = json.loads(json.dumps(rendered.body["input"]))
            return rendered

        monkeypatch.setattr(response_adapter, "wire_request", capture_request)

        gateway = ModelHubTurnGateway(service)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        hub = SimpleNamespace(controller=SimpleNamespace(model_hub_runtime=router))
        client = OpenAIResponsesAdapter(gateway=True)

        yield SimpleNamespace(
            base_url=base_url,
            store=store,
            service=service,
            supervisor=supervisor,
            gateway=gateway,
            router=router,
            hub=hub,
            client=client,
            record=record,
        )
    finally:
        responses_native.forget(session_id)
        if client is not None:
            await client.aclose()
        if gateway is not None:
            await gateway.close()
        if supervisor is not None:
            await asyncio.to_thread(supervisor.stop)
        await runner.cleanup()


async def _run_turn(env, db, session_id: str, turn_id: str, history: tuple, *, before_send=None):
    hop = await launch(env.hub, claim(db, session_id, turn_id))
    accept(db, turn_id)
    ep = selection_from_hop(hop).endpoint
    row = {
        "grant": bool(hop.get("native_responses_grant")),
        "refusal": hop.get("native_responses_refusal"),
        "source": ep.source_id,
        "model": ep.model_id,
    }
    env.record["turns"].append(row)
    if before_send is not None:
        await before_send(turn_id)
    obs = ThreadObservation(session_id)
    req = replace(_request("openai_responses"), endpoint=ep, messages=history, thread_observation=obs)
    events = await asyncio.wait_for(_events(env.client, req), 30)
    result = events[-1]
    row.update(attempts=obs.attempts, result=type(result).__name__)
    return hop, obs, events, result


@pytest.mark.asyncio
async def test_default_off_real_engine_two_turns_http_only(engine, tmp_path, monkeypatch) -> None:
    """With the opt-in marker absent, two turns stay on ordinary full-history HTTP with zero WS activity."""
    sid = "ses_native_e2e_off"
    async with _native_harness(tmp_path, monkeypatch, session_id=sid, enabled=False) as env:
        history: tuple = (UserMessage((TextBlock("remember violet"),)),)
        _hop1, _obs1, _ev1, r1 = await _run_turn(env, engine, sid, "turn_off_0", history)
        assert isinstance(r1, Done), r1
        await settle(engine, env.router, "turn_off_0")

        history += (r1.message, UserMessage((TextBlock("which marker?"),)))
        _hop2, _obs2, _ev2, r2 = await _run_turn(env, engine, sid, "turn_off_1", history)
        assert isinstance(r2, Done), r2
        await settle(engine, env.router, "turn_off_1")

        provider = env.record["provider"]
        assert [p["kind"] for p in provider] == ["http", "http"]
        assert all(p["authorization"] == f"Bearer {KEY_PRIMARY}" and p["model"] == MODEL for p in provider)
        assert not env.record["dials"] and not env.record["upgrades"] and not env.record["engine_tx"]
        assert len(env.record["ordinary"]) == 2
        assert all(not turn["grant"] for turn in env.record["turns"])
        assert [a["mode"] for t in env.record["turns"] for a in t["attempts"]] == ["direct_full", "direct_full"]
        assert all("admission_refusal" not in a for t in env.record["turns"] for a in t["attempts"])
        assert _input_texts(provider[0]["input"]) == ["remember violet"]
        assert _input_texts(provider[1]["input"]) == ["remember violet", "violet", "which marker?"]
        assert provider[0]["parent"] is None and provider[1]["parent"] is None


@pytest.mark.asyncio
async def test_on_real_engine_two_turns_continue_over_one_ws(engine, tmp_path, monkeypatch) -> None:
    """With the marker enabled, two API-key turns reuse one WS and commit matching provider frame byte counts."""
    sid = "ses_native_e2e_on"
    async with _native_harness(tmp_path, monkeypatch, session_id=sid, enabled=True) as env:
        history: tuple = (UserMessage((TextBlock("remember violet"),)),)
        _hop1, _obs1, _ev1, r1 = await _run_turn(env, engine, sid, "turn_on_0", history)
        assert isinstance(r1, Done), r1
        await settle(engine, env.router, "turn_on_0")

        history += (r1.message, UserMessage((TextBlock("which marker?"),)))
        _hop2, _obs2, _ev2, r2 = await _run_turn(env, engine, sid, "turn_on_1", history)
        assert isinstance(r2, Done), r2
        await settle(engine, env.router, "turn_on_1")

        provider = env.record["provider"]
        assert [p["kind"] for p in provider] == ["ws", "ws"]
        assert all(p["authorization"] == f"Bearer {KEY_PRIMARY}" and p["model"] == MODEL for p in provider)
        assert len(env.record["dials"]) == len(env.record["upgrades"]) == 1
        assert len(env.record["engine_tx"]) == 2 and not env.record["ordinary"]
        assert provider[0]["parent"] is None and provider[1]["parent"] == "resp_1"
        assert _input_texts(provider[1]["input"]) == ["which marker?"]
        commits = [frame for frame in env.record["engine_rx"] if frame["type"] == "native.committed"]
        assert len(commits) == 2
        assert [c["frame_bytes"] for c in commits] == [p["length"] for p in provider]


@pytest.mark.asyncio
async def test_on_real_engine_local_context_edit_not_sent_hands_back_same_source_http(
    engine, tmp_path, monkeypatch
) -> None:
    """Local context_edit invalidates the Turn 2 delta before write and hands back full HTTP on the primary Source."""
    sid = "ses_native_e2e_ctx_edit"
    async with _native_harness(tmp_path, monkeypatch, session_id=sid, enabled=True, with_backup=True) as env:
        history: tuple = (UserMessage((TextBlock("remember violet"),)),)
        _hop1, _obs1, _ev1, r1 = await _run_turn(env, engine, sid, "turn_ctx_0", history)
        assert isinstance(r1, Done), r1
        await settle(engine, env.router, "turn_ctx_0")

        async def append_context_edit(turn_id: str) -> None:
            await SQLiteTranscriptStore(engine).append_payload(sid, "context_edit", {"version": 1}, turn_id=turn_id)

        history += (r1.message, UserMessage((TextBlock("which marker?"),)))
        _hop2, _obs2, _ev2, r2 = await _run_turn(
            env, engine, sid, "turn_ctx_1", history, before_send=append_context_edit
        )
        assert isinstance(r2, Done), r2
        await settle(engine, env.router, "turn_ctx_1")

        provider = env.record["provider"]
        assert [p["kind"] for p in provider] == ["ws", "http"]
        assert all(p["authorization"] == f"Bearer {KEY_PRIMARY}" for p in provider)
        assert not any(p["authorization"] == f"Bearer {KEY_BACKUP}" for p in provider)
        assert len(env.record["dials"]) == len(env.record["upgrades"]) == 1
        assert len(env.record["engine_tx"]) == 1 and len(env.record["ordinary"]) == 1
        assert [a["mode"] for a in env.record["turns"][1]["attempts"]] == ["continue", "direct_full"]
        assert provider[1]["parent"] is None
        assert provider[1]["input"] == env.record["turns"][1]["canonical_input"]
        assert _input_texts(provider[1]["input"]) == ["remember violet", "violet", "which marker?"]


@pytest.mark.asyncio
async def test_on_real_engine_ws_upgrade_426_not_sent_hands_back_same_source_http(
    engine, tmp_path, monkeypatch
) -> None:
    """Engine-originated not_sent: loopback peer refuses WS upgrade (426) after a grant.

    The real engine returns ``native.rejected`` with ``disposition="not_sent"`` and
    Avibe hands back one ordinary HTTP POST carrying the full history on the same
    primary Source, with no ``previous_response_id`` and zero calls on the backup.
    """
    sid = "ses_native_e2e_426"
    async with _native_harness(
        tmp_path,
        monkeypatch,
        session_id=sid,
        enabled=True,
        with_backup=True,
        peer_mode="reject_ws_upgrade_426",
    ) as env:
        history = (
            UserMessage((TextBlock("remember violet"),)),
            AssistantMessage(
                (TextBlock("violet"),),
                origin=Origin(provider="openai", api="openai_responses", model=MODEL),
                stop_reason="stop",
            ),
            UserMessage((TextBlock("which marker?"),)),
        )
        _hop, obs, _ev, result = await _run_turn(env, engine, sid, "turn_426_0", history)
        assert isinstance(result, Done), result
        await settle(engine, env.router, "turn_426_0")

        assert env.record["turns"][0]["grant"] is True
        assert len(env.record["dials"]) == 1
        assert len(env.record["ws_upgrade_attempts"]) == 1
        assert env.record["ws_upgrade_attempts"][0]["authorization"] == f"Bearer {KEY_PRIMARY}"
        assert not env.record["upgrades"]
        rejected = [frame for frame in env.record["engine_rx"] if frame["type"] == "native.rejected"]
        assert rejected == [{"type": "native.rejected", "disposition": "not_sent"}]
        assert [a["mode"] for a in obs.attempts] == ["create", "direct_full"]

        provider = env.record["provider"]
        assert len(provider) == 1 and provider[0]["kind"] == "http"
        assert provider[0]["path"] == "/v1/responses"
        assert provider[0]["authorization"] == f"Bearer {KEY_PRIMARY}"
        assert not any(p["authorization"] == f"Bearer {KEY_BACKUP}" for p in provider)
        assert provider[0]["parent"] is None
        assert provider[0]["input"] == env.record["turns"][0]["canonical_input"]
        assert _input_texts(provider[0]["input"]) == ["remember violet", "violet", "which marker?"]
        assert len(env.record["ordinary"]) == 1 and env.record["ordinary"][0]["source"] == PRIMARY_SRC


@pytest.mark.asyncio
async def test_on_real_engine_previous_response_not_found_is_terminal_on_v2(
    engine, tmp_path, monkeypatch
) -> None:
    """Lost parent is terminal on responses.native.v2.

    Avibe negotiates only ``responses.native.v2``. In the engine
    (``sdk/cliproxy/executor/native_turn.go:132-134`` and ``:158-159``), v2 sets
    ``ProviderScoped=true``, strips local ``event_id`` before sending upstream,
    and routes frames through ``observeProviderFrame``, which refuses to let an
    uncorrelated pre-``response.created`` error (including
    ``previous_response_not_found``) authorize replay. The real engine therefore
    emits ``native.rejected`` with ``disposition="unknown"`` rather than
    ``parent_rejected``, and Avibe fails closed with a terminal non-retryable,
    non-continuable ``ProviderError``, zero WS rebuild, and zero HTTP fallback.
    (Avibe's own ``parent_rejected`` rebuild handler remains covered by the
    synthetic-peer unit test
    ``tests/test_vibey_native_responses.py::test_adapter_uses_only_committed_parent_across_real_turn_admissions``.)
    """
    sid = "ses_native_e2e_lost_parent"
    async with _native_harness(
        tmp_path,
        monkeypatch,
        session_id=sid,
        enabled=True,
        with_backup=True,
        peer_mode="previous_response_not_found_on_2",
    ) as env:
        history: tuple = (UserMessage((TextBlock("remember violet"),)),)
        _hop1, _obs1, _ev1, r1 = await _run_turn(env, engine, sid, "turn_lp_0", history)
        assert isinstance(r1, Done), r1
        await settle(engine, env.router, "turn_lp_0")

        history += (r1.message, UserMessage((TextBlock("which marker?"),)))
        _hop2, obs2, _ev2, r2 = await _run_turn(env, engine, sid, "turn_lp_1", history)
        assert isinstance(r2, ProviderError), (r2, env.record)
        assert not r2.retryable and not r2.continuable

        provider = env.record["provider"]
        assert [p["kind"] for p in provider] == ["ws", "ws"]
        assert provider[1]["parent"] == "resp_1"
        assert len(env.record["dials"]) == len(env.record["upgrades"]) == 1
        assert len(env.record["engine_tx"]) == 2
        assert not env.record["ordinary"]
        assert not any(p["authorization"] == f"Bearer {KEY_BACKUP}" for p in provider)
        rejected = [frame for frame in env.record["engine_rx"] if frame["type"] == "native.rejected"]
        assert rejected == [{"type": "native.rejected", "disposition": "unknown"}]
        assert [a["mode"] for a in obs2.attempts] == ["continue"]


@pytest.mark.asyncio
async def test_on_real_engine_uncertain_transport_abort_is_terminal_no_replay(
    engine, tmp_path, monkeypatch
) -> None:
    """Mid-frame TCP abort on Turn 2 fails closed with no replay and no HTTP fallback."""
    sid = "ses_native_e2e_abort"
    async with _native_harness(
        tmp_path, monkeypatch, session_id=sid, enabled=True, peer_mode="abort_on_2"
    ) as env:
        history: tuple = (UserMessage((TextBlock("remember violet"),)),)
        _hop1, _obs1, _ev1, r1 = await _run_turn(env, engine, sid, "turn_abort_0", history)
        assert isinstance(r1, Done), r1
        await settle(engine, env.router, "turn_abort_0")

        history += (r1.message, UserMessage((TextBlock("which marker?"),)))
        _hop2, _obs2, _ev2, r2 = await _run_turn(env, engine, sid, "turn_abort_1", history)
        assert isinstance(r2, ProviderError) and not r2.retryable and not r2.continuable, (r2, env.record)

        provider = env.record["provider"]
        assert [p["kind"] for p in provider] == ["ws", "ws"]
        assert provider[1]["parent"] == "resp_1"
        assert len(env.record["dials"]) == len(env.record["upgrades"]) == 1
        assert not env.record["ordinary"]


@pytest.mark.asyncio
async def test_on_real_engine_upstream_429_after_partial_text_is_terminal_and_preserves_partial(
    engine, tmp_path, monkeypatch
) -> None:
    """Upstream 429 response.failed after partial text surfaces terminal ProviderError with partial preserved."""
    sid = "ses_native_e2e_429"
    async with _native_harness(
        tmp_path,
        monkeypatch,
        session_id=sid,
        enabled=True,
        with_backup=True,
        peer_mode="upstream_429_after_partial",
    ) as env:
        history = (UserMessage((TextBlock("remember violet"),)),)
        _hop, obs, _ev, result = await _run_turn(env, engine, sid, "turn_429_0", history)
        assert isinstance(result, ProviderError), result
        assert not result.retryable and not result.continuable
        assert result.status == 429
        assert result.message == "Upstream rate limit exceeded."
        assert "synthetic-upstream-secret-detail" not in result.message
        assert result.partial is not None
        assert result.partial.content[0].text == "partial answer"

        provider = env.record["provider"]
        assert [p["kind"] for p in provider] == ["ws"]
        assert provider[0]["authorization"] == f"Bearer {KEY_PRIMARY}"
        assert not any(p["authorization"] == f"Bearer {KEY_BACKUP}" for p in provider)
        assert len(env.record["dials"]) == len(env.record["upgrades"]) == 1
        assert not env.record["ordinary"]
        assert len(obs.attempts) == 1 and obs.attempts[0]["outcome"] == "upstream_error"
        assert obs.attempts[0]["engine_create_bytes"] is None
        upstream_errors = [frame for frame in env.record["engine_rx"] if frame["type"] == "native.upstream_error"]
        assert upstream_errors == [
            {
                "type": "native.upstream_error",
                "status": 429,
                "code": "rate_limited",
                "message": "Upstream rate limit exceeded.",
            }
        ]
        assert env.service._source(env.service.store.load(), PRIMARY_SRC).state.status == "cooldown"


@pytest.mark.asyncio
async def test_on_real_engine_oauth_subscription_gets_no_grant_and_zero_ws_dials(
    engine, tmp_path, monkeypatch
) -> None:
    """OAuth/subscription Sources are excluded from native Responses even with the opt-in marker present."""
    sid = "ses_native_e2e_oauth"
    async with _native_harness(tmp_path, monkeypatch, session_id=sid, enabled=True, oauth=True) as env:
        result = await resolved_launch(env.hub, claim(engine, sid, "turn_oauth_0"))
        accept(engine, "turn_oauth_0")
        ep = selection_from_hop(result.to_hop_resolution()).endpoint
        assert ep.source_id == PRIMARY_SRC
        assert result.native_responses_grant is None
        assert result.native_responses_refusal is NativeRefusal.PROJECTION
        assert env.supervisor.native_route(PRIMARY_SRC, MODEL) is None
        assert not env.record["dials"] and not env.record["upgrades"] and not env.record["provider"]


@pytest.mark.asyncio
async def test_on_real_engine_key_rotation_and_reload_invalidates_parent(
    engine, tmp_path, monkeypatch
) -> None:
    """Rotating the API key and reloading the supervisor between turns invalidates the prior parent."""
    sid = "ses_native_e2e_reload"
    async with _native_harness(tmp_path, monkeypatch, session_id=sid, enabled=True) as env:
        initial_pid = env.supervisor._process.pid  # type: ignore[union-attr]
        initial_generation = env.supervisor._config_generation

        history: tuple = (UserMessage((TextBlock("remember violet"),)),)
        _hop1, _obs1, _ev1, r1 = await _run_turn(env, engine, sid, "turn_reload_0", history)
        assert isinstance(r1, Done), r1
        await settle(engine, env.router, "turn_reload_0")
        assert env.record["provider"][0]["authorization"] == f"Bearer {KEY_PRIMARY}"

        # Rotate the API key and hot-reload the live supervisor config.
        rotated_ref = env.store.store_api_key(
            KEY_PRIMARY_ROTATED,
            vendor="openai",
            protocol="openai_responses",
            base_url=env.base_url,
        )
        config = env.service.store.load()
        config.sources[0].credential_ref = rotated_ref
        env.service.store.save(config)
        await env.service._sync_sources(config)
        assert env.supervisor._process.pid == initial_pid  # type: ignore[union-attr]
        assert env.supervisor._config_generation > initial_generation

        history += (r1.message, UserMessage((TextBlock("which marker?"),)))
        _hop2, _obs2, _ev2, r2 = await _run_turn(env, engine, sid, "turn_reload_1", history)
        assert isinstance(r2, Done), r2
        await settle(engine, env.router, "turn_reload_1")

        provider = env.record["provider"]
        assert len(provider) == 2
        assert provider[0]["authorization"] == f"Bearer {KEY_PRIMARY}"
        assert provider[1]["authorization"] == f"Bearer {KEY_PRIMARY_ROTATED}"
        assert provider[1]["parent"] is None
        assert _input_texts(provider[1]["input"]) == ["remember violet", "violet", "which marker?"]
        assert provider[1]["input"] == env.record["turns"][1]["canonical_input"]
        assert all(
            p["parent"] is None for p in provider if p["authorization"] == f"Bearer {KEY_PRIMARY_ROTATED}"
        )
