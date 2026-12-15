"""Focused contract tests for OpenCode 2.x native HTTP transport, lifecycle, continuity, and auth."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
from aiohttp import web
import pytest

from config.v2_sessions import ActivePollInfo
from core.handlers.model_hub import migration as mh_migration
from core.services.session_fork import reserve_forked_session
from modules.agents.base import AgentRequest
from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider
from modules.agents.opencode import client_manager as oc_client_manager
from modules.agents.opencode import picker_inventory
from modules.agents.opencode import server as oc_server
from modules.agents.opencode.agent import OpenCodeAgent
from modules.agents.opencode.poll_loop import OpenCodePollLoop
from modules.agents.opencode.session import (
    OpenCodeSessionManager,
    read_continuity_checkpoint,
    verify_session_continuity,
    write_continuity_checkpoint,
)
from modules.agents.opencode.v2_client import (
    PROTOCOL_V1,
    PROTOCOL_V2,
    OpenCodeForkBoundaryUnavailableError,
    OpenCodeHistoryContinuityError,
    OpenCodePluginNotReadyError,
    OpenCodeUnsupportedProtocolError,
    OpenCodeV2Generation,
    OpenCodeV2ServerClient,
    generation_auth_path,
    protocol_for_version,
    read_v2_credential_metadata_sync,
    v2_generation_plugin_dir,
    v2_generation_ready_dir,
    verify_v2_plugin_ready,
    write_generation_auth_secret,
    write_v2_generation_plugin,
)
from modules.im import MessageContext
from modules.sessions_facade import SessionsFacade


async def _start_test_http_server(routes: list[tuple[str, str, object]]):
    app = web.Application()
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}", port


@asynccontextmanager
async def _v2_client_server(routes: list[tuple[str, str, object]], *, auth_secret: str = "secret", **client_kwargs):
    runner, base_url, port = await _start_test_http_server(routes)
    client = OpenCodeV2ServerClient(base_url, auth_secret=auth_secret, **client_kwargs)
    try:
        yield client, base_url, port
    finally:
        await client.close_http_session()
        await runner.cleanup()


def _make_marker_sessions(polls: dict[str, ActivePollInfo] | None = None, *, on_remove=None):
    store: dict[tuple[str, str, str, str], dict] = {}
    poll_map = polls if polls is not None else {}

    def _remove(oid: str):
        if on_remove is not None:
            on_remove(oid)
        poll_map.pop(oid, None)

    sessions = SimpleNamespace(
        get_agent_session_id=lambda *_a, **_k: None,
        get_agent_session_runtime_marker=lambda sid, *, backend, native_session_id, key: store.get(
            (sid, backend, native_session_id, key)
        ),
        set_agent_session_runtime_marker=lambda sid, *, backend, native_session_id, key, value: store.__setitem__(
            (sid, backend, native_session_id, key), dict(value)
        )
        or True,
        get_active_poll=poll_map.get,
        get_all_active_polls=lambda: dict(poll_map),
        remove_active_poll=_remove,
        update_active_poll_state=lambda *_a, **_k: None,
    )
    return sessions, store


def _setup_isolated_home(
    tmp_path: Path, monkeypatch, name: str, opencode_config: dict | None = None
) -> Path:
    home = tmp_path / name
    cfg_dir = home / ".config" / "opencode"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    if opencode_config is not None:
        (cfg_dir / "opencode.json").write_text(json.dumps(opencode_config, indent=2), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls, h=home: h))
    return home


def _make_wb_request(
    text: str = "hi",
    *,
    base_session_id: str = "ses_wb",
    platform_specific: dict | None = None,
) -> AgentRequest:
    ps = {"agent_session_id": base_session_id} if platform_specific is None else platform_specific
    return AgentRequest(
        context=MessageContext(user_id="u1", channel_id="c1", platform="avibe", platform_specific=ps),
        message=text,
        user_message=text,
        working_path="/tmp/work",
        base_session_id=base_session_id,
        composite_session_id=f"{base_session_id}:/tmp/work",
        session_key=f"avibe::{base_session_id}",
    )


def _make_wb_poll(
    opencode_session_id: str = "oc_1",
    *,
    baseline_message_ids: list[str] | tuple[str, ...] = (),
    base_session_id: str = "ses_wb",
    extra_indicator: dict | None = None,
) -> ActivePollInfo:
    indicator = {
        "platform": "avibe",
        "opencode_native_steering": {"target_session_id": base_session_id, "logical_turn_id": "turn_1"},
        **(extra_indicator or {}),
    }
    return ActivePollInfo(
        opencode_session_id=opencode_session_id,
        base_session_id=base_session_id,
        channel_id="c1",
        thread_id="t1",
        settings_key="k1",
        working_path="/tmp/work",
        platform="avibe",
        baseline_message_ids=list(baseline_message_ids),
        processing_indicator=indicator,
    )


def _make_poll_agent(sessions, *, on_record=None):
    from core.processing_indicator import ProcessingIndicatorService

    controller = SimpleNamespace(config=SimpleNamespace(language="en"))
    controller.processing_indicator = ProcessingIndicatorService(controller)

    class _PollAgent:
        def __init__(self):
            self.controller = controller
            self._session_manager = SimpleNamespace(get_agent_session_id=lambda _b: "ses_wb")
            self.sessions = sessions

        async def _record_continuity_checkpoint(self, agent_session_id, native_session_id, server, message_id):
            if on_record is not None:
                on_record(agent_session_id, native_session_id, server, message_id)
            else:
                await asyncio.to_thread(
                    write_continuity_checkpoint,
                    self.sessions,
                    agent_session_id,
                    native_session_id,
                    protocol=getattr(server, "protocol", PROTOCOL_V1),
                    last_completed_message_id=message_id,
                )

        async def _record_model_hub_failure(self, *_a, **_k):
            return None

        async def _remove_ack_reaction(self, *_a, **_k):
            return None

        def _get_formatter(self, _ctx):
            return SimpleNamespace(format_toolcall=lambda *_a, **_k: "tool")

        def _to_relative_path(self, path, _root):
            return path

    return _PollAgent()


def _seed_v2_opencode_db(db_path: Path, *, sessions: list[tuple], messages: list[tuple], credentials: list[tuple] = ()) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY,
                parent_id TEXT,
                directory TEXT,
                title TEXT,
                time_created INTEGER,
                time_updated INTEGER,
                time_archived INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY,
                session_id TEXT,
                type TEXT,
                seq INTEGER,
                time_created INTEGER,
                time_updated INTEGER,
                data TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE credential (
                id TEXT PRIMARY KEY,
                integration_id TEXT,
                active INTEGER,
                connector_id TEXT,
                method_id TEXT,
                value TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?)",
            sessions,
        )
        conn.executemany(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            messages,
        )
        conn.executemany(
            "INSERT INTO credential VALUES (?, ?, ?, ?, ?, ?)",
            credentials,
        )


def test_protocol_version_selection_and_v1_html_rejection():
    """Contract: 1.x->v1, 2.x->v2, other majors rejected; V1 health rejects 200 HTML.
    Regression: V1 client misreading V2 SPA HTML fallback on /global/health as healthy.
    Gap: Existing V1 server tests only cover JSON /global/health responses.
    """
    assert protocol_for_version("1.19.6") == PROTOCOL_V1
    assert protocol_for_version("2.0.32") == PROTOCOL_V2
    assert protocol_for_version(None, allow_unknown_as_v1=True) == PROTOCOL_V1
    with pytest.raises(OpenCodeUnsupportedProtocolError):
        protocol_for_version("3.0.0")
    with pytest.raises(OpenCodeUnsupportedProtocolError):
        protocol_for_version("0.9.1")

    async def scenario():
        async def html_health(_req):
            return web.Response(text="<!doctype html><html><body>UI</body></html>", content_type="text/html")

        runner, _url, port = await _start_test_http_server([("GET", "/global/health", html_health)])
        try:
            gen = oc_server.OpenCodeGeneration(
                generation_id="ocg_v1_html",
                pid=12345,
                port=port,
                spec_digest="spec",
                process_created_at=1.0,
            )
            try:
                assert await gen.is_healthy() is False
            finally:
                await gen.close_http_session()
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_v2_client_auth_no_redirects_sanitized_errors_and_missing_secret_fail_closed():
    """Contract: V2 client sends Basic auth, disables redirects, rejects HTML, sanitizes errors, fails closed without secret.
    Regression: Credentials leaked across redirects or raw upstream response bodies leaked in error strings.
    Gap: V1 client is unauthenticated and returns raw response text.
    """
    secret = "syn-v2-secret-value"
    expected_auth = "Basic " + base64.b64encode(f"opencode:{secret}".encode()).decode("ascii")
    seen_auth: list[str | None] = []

    async def scenario():
        async def info_handler(req):
            seen_auth.append(req.headers.get("Authorization"))
            return web.json_response({"version": "2.0.32", "pid": 4242, "capabilities": {}})

        async def redirect_handler(_req):
            return web.Response(status=302, headers={"Location": "http://127.0.0.1:9/leak"})

        async def error_handler(_req):
            return web.Response(
                status=500,
                text="RAW_INTERNAL_SECRET_BODY_DO_NOT_LEAK",
                content_type="text/plain",
            )

        async def html_handler(_req):
            return web.Response(text="<html>SPA</html>", content_type="text/html")

        runner, base_url, _port = await _start_test_http_server([
            ("GET", "/api/info", info_handler),
            ("GET", "/api/redirect", redirect_handler),
            ("GET", "/api/fail", error_handler),
            ("GET", "/api/html", html_handler),
        ])
        try:
            unauth = OpenCodeV2ServerClient(base_url, auth_secret=None)
            try:
                with pytest.raises(RuntimeError, match="authentication secret is missing"):
                    await unauth._request_json("GET", "/api/info")
            finally:
                await unauth.close_http_session()

            client = OpenCodeV2ServerClient(base_url, auth_secret=secret)
            try:
                assert await client.get_version() == "2.0.32"
                assert seen_auth == [expected_auth]

                with pytest.raises(RuntimeError, match="HTTP 302"):
                    await client._request_json("GET", "/api/redirect")

                with pytest.raises(RuntimeError) as exc_info:
                    await client._request_json("GET", "/api/fail")
                assert "HTTP 500" in str(exc_info.value)
                assert "RAW_INTERNAL_SECRET_BODY_DO_NOT_LEAK" not in str(exc_info.value)

                with pytest.raises(RuntimeError, match="non-JSON"):
                    await client._request_json("GET", "/api/html")
            finally:
                await client.close_http_session()
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_listener_ownership_checked_before_authenticated_probe_and_record_excludes_secret(tmp_path, monkeypatch):
    """Contract: Startup and adoption check _pid_listens_on BEFORE sending authenticated probes; record omits secret; cleanup removes artifacts.
    Regression: Foreign process winning port receives Basic auth credentials; secret leaks to JSON record or survives stop.
    Gap: Existing V1 generation tests probe health before checking port ownership.
    """
    records_dir = tmp_path / "generations"
    monkeypatch.setattr(oc_server, "generation_records_dir", lambda: records_dir)
    monkeypatch.setattr(oc_server, "_ADOPTION_PROBES", 2)
    monkeypatch.setattr(oc_server, "_ADOPTION_PROBE_INTERVAL_SECONDS", 0)

    received_requests: list[str] = []

    async def scenario():
        async def info_handler(req):
            received_requests.append(req.headers.get("Authorization") or "")
            return web.json_response({"version": "2.0.32", "pid": 99999})

        runner, _url, port = await _start_test_http_server([("GET", "/api/info", info_handler)])
        try:
            gen_id = "ocg_v2_sec_1"
            secret = "top-secret-generation-token"
            write_generation_auth_secret(records_dir, gen_id, secret)
            write_v2_generation_plugin(records_dir, gen_id)
            assert generation_auth_path(records_dir, gen_id).stat().st_mode & 0o777 == 0o600

            gen = OpenCodeV2Generation(
                generation_id=gen_id,
                pid=99999,
                port=port,
                spec_digest="spec-v2",
                process_created_at=10.0,
                auth_secret=secret,
                plugin_ready_dir=v2_generation_ready_dir(records_dir, gen_id),
            )
            record_data = gen.record()
            assert record_data["protocol"] == PROTOCOL_V2
            assert secret not in json.dumps(record_data)

            # Foreign listener: _pid_listens_on returns False -> ZERO auth probes sent!
            monkeypatch.setattr(oc_server, "_pid_listens_on", lambda pid, p: False)
            try:
                assert await oc_server._serves_after_restart(gen) is False
                assert received_requests == []
            finally:
                await gen.close_http_session()

            # Cleanup removes .json, .auth, .plugin, and .ready.
            gen.write_record()
            oc_server.forget_record(gen.record_path)
            assert not gen.record_path.exists()
            assert not generation_auth_path(records_dir, gen_id).exists()
            assert not v2_generation_plugin_dir(records_dir, gen_id).exists()
            assert not v2_generation_ready_dir(records_dir, gen_id).exists()
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_v2_lease_loads_secret_locally_and_adoption_refuses_missing_secret(tmp_path, monkeypatch):
    """Contract: Leased UI V2 client loads .auth locally (never over IPC) and adoption refuses V2 records without .auth.
    Regression: V2 leased client fails auth or IPC payload exposes secret; secretless V2 generation adopted unauthenticated.
    Gap: V1 leases have no auth secret.
    """
    records_dir = tmp_path / "generations"
    monkeypatch.setattr(oc_server, "generation_records_dir", lambda: records_dir)
    monkeypatch.setattr(oc_client_manager, "generation_records_dir", lambda: records_dir)

    gen_id = "ocg_v2_lease_1"
    secret = "local-lease-secret"
    write_generation_auth_secret(records_dir, gen_id, secret)

    async def fake_create_lease(_purpose, *, ttl_seconds):
        return {
            "status_code": 200,
            "body": {
                "ok": True,
                "lease_id": "ocl_v2_1",
                "generation_id": gen_id,
                "base_url": "http://127.0.0.1:41234",
                "protocol": "v2",
                "request_timeout_seconds": 60,
                "model_hub_provider_ids": [],
            },
        }

    from vibe import internal_client

    monkeypatch.setattr(internal_client, "create_opencode_generation_lease", fake_create_lease)
    monkeypatch.setattr(internal_client, "release_opencode_generation_lease", AsyncMock(return_value={"ok": True}))

    async def scenario():
        lease = await oc_client_manager.lease_opencode_server("ui test", ttl_seconds=30.0)
        try:
            assert isinstance(lease.server, OpenCodeV2ServerClient)
            assert lease.server.protocol == PROTOCOL_V2
            assert lease.server.has_auth is True
        finally:
            await lease.release()

        # Missing auth secret -> fail closed and release lease!
        generation_auth_path(records_dir, gen_id).unlink()
        with pytest.raises(oc_client_manager.OpenCodeRuntimeUnavailableError) as exc_info:
            await oc_client_manager.lease_opencode_server("ui test", ttl_seconds=30.0)
        assert exc_info.value.reason == "opencode_auth_unavailable"

    asyncio.run(scenario())


def test_v2_list_messages_newest_first_bounded_dedup_and_truncation_failure():
    """Contract: list_messages paginates order=desc without order on cursor pages, deduplicates overlaps, stops at stop_at_ids, and raises if truncated.
    Regression: order=asc scans full history every poll and silently drops newest messages after page limit.
    Gap: V1 /session/:id/message is unpaginated.
    """
    secret = "pag-secret"
    seen_queries: list[dict[str, str]] = []

    async def scenario():
        async def messages_handler(req):
            q = dict(req.query)
            seen_queries.append(q)
            if "cursor" not in q:
                assert q.get("order") == "desc"
                return web.json_response({
                    "data": [
                        {"id": "idle_3", "type": "idle", "outcome": "failed", "error": {"message": "boom"}, "time": {"created": 300}},
                        {"id": "msg_000000000000000000000000000000aa", "type": "user", "text": "hello", "metadata": {"avibeAttempt": "atm_000000000000000000000000000000aa"}, "time": {"created": 200}},
                        {"id": "msg_overlap", "type": "assistant", "content": [{"type": "text", "text": "mid"}], "time": {"created": 150, "completed": 155}},
                    ],
                    "cursor": {"next": "cur_2"},
                })
            # Page 2 must NOT send `order` alongside `cursor`!
            assert "order" not in q
            assert q["cursor"] == "cur_2"
            return web.json_response({
                "data": [
                    {"id": "msg_overlap", "type": "assistant", "content": [{"type": "text", "text": "stale-dup"}], "time": {"created": 150, "completed": 155}},
                    {"id": "msg_base", "type": "assistant", "content": [{"type": "text", "text": "base"}], "time": {"created": 100, "completed": 105}},
                    {"id": "msg_ancient", "type": "user", "text": "old", "time": {"created": 50}},
                ],
                "cursor": {"next": "cur_3"},
            })

        async with _v2_client_server(
            [("GET", "/api/session/ses_1/message", messages_handler)],
            auth_secret=secret,
        ) as (client, _base_url, _port):
            msgs = await client.list_messages("ses_1", "/repo", stop_at_ids={"msg_base"})
            ids = [m["info"]["id"] for m in msgs]
            # Chronological ascending, deduplicated, ancient row sliced off, terminal idle surfaced inline!
            assert ids == ["msg_base", "msg_overlap", "msg_000000000000000000000000000000aa", "idle_3"]
            # Overlap kept newest copy ("mid", not "stale-dup").
            assert msgs[1]["parts"][0]["text"] == "mid"
            # Attempt ID normalized onto user part for shared receipt matching!
            assert msgs[2]["parts"][0]["id"] == "prt_000000000000000000000000000000aa"
            # Terminal idle failure normalized as completed assistant error!
            assert msgs[3]["info"]["role"] == "assistant"
            assert msgs[3]["info"]["error"]["message"] == "boom"
            assert len(seen_queries) == 2

            # Truncation without reaching boundary raises loudly instead of silently dropping!
            from modules.agents.opencode import v2_client as v2_mod
            orig_cap = v2_mod._MESSAGE_MAX_PAGES
            v2_mod._MESSAGE_MAX_PAGES = 1
            try:
                with pytest.raises(RuntimeError, match="exceeded pagination limit"):
                    await client.list_messages("ses_1", "/repo", stop_at_ids={"msg_missing"})
            finally:
                v2_mod._MESSAGE_MAX_PAGES = orig_cap

    asyncio.run(scenario())


def test_v2_turn_controls_unset_effort_clear_instructions_steer_inbox_and_active_status(tmp_path):
    """Contract: Unset effort omits variant; empty system clears per-session system prompt; steer skips controls; inbox matches attempt; active maps running->busy.
    Regression: Stale effort or system prompt sticks across turns; steer changes model mid-turn; active status not recognized as busy.
    Gap: V1 sends model/variant/system per prompt request.
    """
    import hashlib

    secret = "ctrl-secret"
    ready_dir = tmp_path / "ready"
    sys_file = ready_dir / f"sys_{hashlib.sha256(b'ses_1').hexdigest()}.txt"
    calls: list[tuple[str, str, object]] = []

    async def scenario():
        async def handle_any(req):
            body = await req.json() if req.can_read_body else None
            calls.append((req.method, req.path, body))
            if req.path.endswith("/prompt"):
                return web.json_response({"data": {"id": (body or {}).get("id", "msg_resp")}})
            if req.path.endswith("/inbox"):
                return web.json_response({
                    "data": [{
                        "id": "msg_000000000000000000000000000000bb",
                        "payload": {"metadata": {"avibeAttempt": "atm_000000000000000000000000000000bb"}},
                    }]
                })
            if req.path.endswith("/active"):
                return web.json_response({"data": {"ses_1": {"type": "running"}}})
            return web.json_response({"data": {}})

        async with _v2_client_server(
            [
                ("POST", "/api/session/ses_1/agent", handle_any),
                ("POST", "/api/session/ses_1/model", handle_any),
                ("POST", "/api/session/ses_1/prompt", handle_any),
                ("GET", "/api/session/ses_1/inbox", handle_any),
                ("GET", "/api/session/active", handle_any),
            ],
            auth_secret=secret,
            plugin_ready_dir=ready_dir,
        ) as (client, _base_url, _port):
            # Turn 1: explicit effort + system instructions
            await client.prompt_async(
                "ses_1", "/repo", "hi",
                agent="build",
                model={"providerID": "openai", "modelID": "gpt-5"},
                reasoning_effort="high",
                system="be concise",
                attempt_id="atm_000000000000000000000000000000bb",
            )
            assert ("POST", "/api/session/ses_1/model", {"model": {"providerID": "openai", "id": "gpt-5", "variant": "high"}}) in calls
            assert sys_file.read_text(encoding="utf-8") == "be concise"

            # Turn 2: unset effort (omits variant) + empty system (clears stale file)
            calls.clear()
            await client.prompt_async(
                "ses_1", "/repo", "hi2",
                model={"providerID": "openai", "modelID": "gpt-5"},
                reasoning_effort=None,
                system=None,
            )
            assert ("POST", "/api/session/ses_1/model", {"model": {"providerID": "openai", "id": "gpt-5"}}) in calls
            assert not sys_file.exists()

            # Steer: skips agent/model/instructions completely
            calls.clear()
            await client.prompt_async(
                "ses_1", "/repo", "steer msg",
                agent="plan",
                model={"providerID": "anthropic", "modelID": "claude"},
                reasoning_effort="high",
                system="new sys",
                is_steer=True,
            )
            assert [c[1] for c in calls] == ["/api/session/ses_1/prompt"]

            # Inbox receipt & active status translation
            assert await client.find_pending_attempt("ses_1", "/repo", "atm_000000000000000000000000000000bb") == "msg_000000000000000000000000000000bb"
            assert await client.get_session_status("ses_1", "/repo") == {"type": "busy"}

    asyncio.run(scenario())


def test_v2_oauth_attempt_id_and_credential_removal_ownership():
    """Contract: V2 OAuth propagates attemptID across start/wait/cancel; remove_provider_auth deletes ONLY matching integrationID.
    Regression: Removing one provider deletes another provider's credentials; OAuth poll/cancel drops attemptID.
    Gap: V1 OAuth has no attemptID and deletes by provider path directly.
    """
    secret = "auth-secret"
    deleted_creds: list[str] = []
    cancelled_attempts: list[str] = []

    async def scenario():
        async def integrations(_req):
            return web.json_response({
                "data": [{
                    "id": "openai",
                    "name": "OpenAI",
                    "methods": [{"id": "device", "type": "oauth", "label": "Device"}],
                    "connections": [{"type": "credential", "id": "cred_oai", "label": "OpenAI", "method": "oauth"}],
                }]
            })

        async def start_oauth(req):
            body = await req.json()
            assert body == {"methodID": "device"}
            return web.json_response({
                "data": {"attemptID": "att_123", "url": "https://example.test/auth", "instructions": "Enter code: ABCD-1234", "mode": "auto"}
            })

        async def poll_oauth(_req):
            return web.json_response({"data": {"status": "complete"}})

        async def cancel_oauth(req):
            cancelled_attempts.append(req.match_info["aid"])
            return web.Response(status=204)

        async def list_creds(_req):
            return web.json_response({
                "data": [
                    {"id": "cred_oai", "integrationID": "openai"},
                    {"id": "cred_ant", "integrationID": "anthropic"},
                ]
            })

        async def del_cred(req):
            deleted_creds.append(req.match_info["cid"])
            return web.Response(status=204)

        async with _v2_client_server(
            [
                ("GET", "/api/provider", lambda _req: web.json_response({"data": [{"id": "openai", "integrationID": "openai"}]})),
                ("GET", "/api/integration", integrations),
                ("POST", "/api/integration/openai/connect/oauth", start_oauth),
                ("GET", "/api/integration/openai/connect/oauth/att_123", poll_oauth),
                ("DELETE", "/api/integration/openai/connect/oauth/{aid}", cancel_oauth),
                ("GET", "/api/credential", list_creds),
                ("DELETE", "/api/credential/{cid}", del_cred),
            ],
            auth_secret=secret,
        ) as (client, _base_url, _port):
            started = await client.start_provider_oauth("openai", method=0)
            assert started["attemptID"] == "att_123"
            assert await client.wait_provider_oauth("openai", attempt_id="att_123", timeout=5.0) == {}
            await client.cancel_provider_oauth("openai", "att_123")
            assert cancelled_attempts == ["att_123"]

            await client.remove_provider_auth("openai")
            assert deleted_creds == ["cred_oai"]

    asyncio.run(scenario())


def test_continuity_guard_prevents_v2_to_v1_downgrade_and_stale_v1_overwrite():
    """Contract: V2 checkpoint rejects V1 downgrade when V2 message is absent, and late V1 completion cannot overwrite V2 checkpoint.
    Regression: Downgrading OpenCode silently loses V2 turns or late V1 writer corrupts continuity state.
    Gap: Master had no cross-version continuity checkpoint.
    """
    sessions, _ = _make_marker_sessions()

    write_continuity_checkpoint(
        sessions, "ses_avibe", "oc_1", protocol=PROTOCOL_V2, last_completed_message_id="msg_v2_b"
    )
    # Late V1 writer must NOT downgrade V2 checkpoint.
    write_continuity_checkpoint(
        sessions, "ses_avibe", "oc_1", protocol=PROTOCOL_V1, last_completed_message_id="msg_v1_a"
    )
    cp = read_continuity_checkpoint(sessions, "ses_avibe", "oc_1")
    assert cp is not None
    assert cp["protocol"] == PROTOCOL_V2
    assert cp["last_completed_message_id"] == "msg_v2_b"

    # Resuming on V1 where msg_v2_b is missing raises downgrade error!
    v1_server = SimpleNamespace(protocol=PROTOCOL_V1)
    with pytest.raises(OpenCodeHistoryContinuityError) as exc_info:
        verify_session_continuity(
            sessions, "ses_avibe", "oc_1", v1_server, [{"info": {"id": "msg_v1_a", "role": "assistant"}}]
        )
    assert exc_info.value.reason == "downgrade"

    # Resuming on V2 with msg_v2_b present succeeds!
    v2_server = SimpleNamespace(protocol=PROTOCOL_V2)
    verify_session_continuity(
        sessions,
        "ses_avibe",
        "oc_1",
        v2_server,
        [{"info": {"id": "msg_v1_a", "role": "assistant"}}, {"info": {"id": "msg_v2_b", "role": "assistant"}}],
    )


@pytest.mark.parametrize("first_turn", [False, True])
def test_running_v2_fork_excludes_entire_steered_turn(tmp_path, first_turn, monkeypatch):
    # A completed assistant step can precede a steer in the same turn.
    db = tmp_path / "opencode.db"
    prior = [] if first_turn else ["user", "assistant", "idle"]
    events = ["model-switched", *prior, "user", "assistant", "user", "assistant"]
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE session_v2(id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE session_message(session_id TEXT, seq INT, id TEXT, type TEXT, data TEXT)")
        conn.execute("CREATE UNIQUE INDEX by_seq ON session_message(session_id, seq)")
        conn.execute("CREATE INDEX by_kind ON session_message(session_id, type, seq)")
        conn.executemany(
            "INSERT INTO session_message VALUES ('src', ?, ?, ?, ?)",
            [(i, f"msg_{i}", kind, '{"time":{"completed":1}}' if i == len(events) - 3 else "{}")
             for i, kind in enumerate(events)],
        )
    provider = OpenCodeNativeSessionProvider(str(db))
    statements = []
    connection = provider._connect()
    connection.set_trace_callback(statements.append)
    monkeypatch.setattr(provider, "_connect", lambda: connection)
    point = provider.running_fork_point_before_latest_user("src", protocol="v2")
    connection.close()
    with sqlite3.connect(db) as conn:
        reads = [sql for sql in statements if "FROM session_message" in sql]
        assert reads
        for sql in reads:
            plan = " ".join(row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
            assert "SEARCH" in plan and "TEMP B-TREE" not in plan, plan
    assert point.available
    assert point.empty_history is first_turn
    assert point.message_id == (None if first_turn else "msg_4")


def test_v2_fork_creates_new_child_only_for_confirmed_empty_source(tmp_path):
    directory = str(tmp_path.resolve())
    created = []

    async def source(request):
        return web.json_response({"id": request.match_info["sid"], "location": {"directory": directory}})

    async def fork(request):
        detail = "Cannot fork empty session: src" if request.match_info["sid"] == "src" else "Invalid fork"
        return web.json_response({"message": detail}, status=400)

    async def create(request):
        created.append(await request.json())
        return web.json_response({"id": "child", "location": {"directory": directory}})

    async def scenario():
        async with _v2_client_server([
            ("GET", "/api/session/{sid}", source),
            ("POST", "/api/session/{sid}/fork", fork),
            ("POST", "/api/session", create),
        ]) as (client, _, _):
            assert (await client.fork_session("src", directory))["id"] == "child"
            with pytest.raises(RuntimeError, match="Cannot fork empty session"):
                await client.fork_session("src", directory, message_id="msg_boundary")
            with pytest.raises(RuntimeError, match="Invalid fork"):
                await client.fork_session("other", directory)
        assert created == [{"location": {"directory": directory}}]

    asyncio.run(scenario())


def test_offline_v2_native_provider_fork_points_and_v2_unresolved_boundary_refusal(tmp_path, monkeypatch):
    """Contract: V2 provider lists/hydrates/titles V2 DB (filtering child/archived), resolves running fork & first-turn empty_history, and V2 fork refuses unresolved boundary.
    Regression: Master V2 reader returned 0 entries; unresolved V2 trim-running fork copied full tip.
    Gap: Existing tests only seed V1 session/message/part tables.
    """
    db_path = tmp_path / "opencode" / "opencode.db"
    workdir = str((tmp_path / "work").resolve())
    _seed_v2_opencode_db(
        db_path,
        sessions=[
            ("ses_main", None, workdir, "V2 Work", 1000, 2000, None),
            ("ses_child", "ses_main", workdir, "Child", 1000, 2100, None),
            ("ses_arch", None, workdir, "Archived", 1000, 2200, 2300),
            ("ses_first", None, workdir, "First Turn", 1000, 1500, None),
        ],
        messages=[
            ("m_u1", "ses_main", "user", 1, 1000, 1000, json.dumps({"text": "A"})),
            ("m_a1", "ses_main", "assistant", 2, 1010, 1020, json.dumps({"content": [{"type": "text", "text": "Reply A"}], "finish": "stop", "time": {"created": 1010, "completed": 1020}})),
            ("m_u2", "ses_main", "user", 3, 1030, 1030, json.dumps({"text": "B"})),
            ("m_a2", "ses_main", "assistant", 4, 1040, 1050, json.dumps({"content": [{"type": "text", "text": "Reply B"}], "finish": "stop", "time": {"created": 1040, "completed": 1050}})),
            ("m_u3", "ses_main", "user", 5, 1060, 1060, json.dumps({"text": "C running"})),
            # First-turn running session (only 1 user message)
            ("m_f1", "ses_first", "user", 1, 1000, 1000, json.dumps({"text": "Only turn"})),
        ],
    )
    provider = OpenCodeNativeSessionProvider(db_path=str(db_path))
    items = provider.list_metadata(workdir)
    assert [i.native_session_id for i in items] == ["ses_main", "ses_first"]
    provider.hydrate_preview(items[0])
    assert items[0].last_agent_message == "Reply B"
    title = provider.get_title(native_session_id="ses_main", working_path=workdir)
    assert title is not None and title.title == "V2 Work"

    # A+B completed + C running -> cuts strictly before m_u3
    pt = provider.running_fork_point_before_latest_user("ses_main", protocol="v2")
    assert pt.available is True
    assert pt.message_id == "m_u3"
    assert pt.empty_history is False

    # First-turn running -> empty_history=True
    pt_first = provider.running_fork_point_before_latest_user("ses_first", protocol="v2")
    assert pt_first.available is True
    assert pt_first.message_id is None
    assert pt_first.empty_history is True

    # Unresolved boundary on V2 must raise OpenCodeForkBoundaryUnavailableError instead of copying full tip
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "empty_xdg"))
    manager = OpenCodeSessionManager(SimpleNamespace(sessions=SimpleNamespace()), "opencode")
    v2_server = SimpleNamespace(protocol=PROTOCOL_V2)
    with pytest.raises(OpenCodeForkBoundaryUnavailableError):
        asyncio.run(
            manager._resolve_running_fork_point(
                v2_server,
                "ses_missing",
                workdir,
                {"trim_latest_running_turn": True, "source_session_id": "avibe_src"},
            )
        )


def test_v2_sqlite_credentials_block_picker_and_migration_and_v2_hub_projection(tmp_path, monkeypatch):
    """Contract: V2 SQLite credentials reject picker profile and block migration before writes; V2 Hub launch spec projects V2 providers, transport=http, and policies idempotently.
    Regression: Opaque V2 SQLite credentials slip through picker/migration; V2 Hub overlay drops transport=http or fails idempotency across compute_launch_spec + _launch_environment.
    Gap: Existing picker/migration/launch-spec tests only seed V1 auth.json and V1 binaries.
    """
    import hashlib
    from vibe.opencode_config import managed_opencode_runtime_config_content

    xdg_data = tmp_path / ".local" / "share"
    xdg_cfg = tmp_path / ".config"
    db_path = xdg_data / "opencode" / "opencode.db"
    _seed_v2_opencode_db(
        db_path,
        sessions=[],
        messages=[],
        credentials=[("cred_1", "openai", 1, "oauth", "device", "SUPER_SECRET_NEVER_READ")],
    )
    meta = read_v2_credential_metadata_sync(db_path=db_path)
    assert len(meta) == 1
    assert meta[0]["integration_id"] == "openai"
    assert "SUPER_SECRET_NEVER_READ" not in json.dumps(meta)

    env = {"HOME": str(tmp_path), "XDG_DATA_HOME": str(xdg_data), "XDG_CONFIG_HOME": str(xdg_cfg), "OPENAI_API_KEY": "sk-test"}
    with pytest.raises(ValueError, match="no stable native credential"):
        picker_inventory._profile(env)

    # Migration blocks V2 SQLite credentials cleanly before any write
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    persisted = mh_migration.PersistedInventory(
        profiles=(),
        guards=(),
        documents={
            mh_migration.opencode_auth_path(tmp_path): None,
            **{p: None for p in mh_migration.opencode_config_paths(tmp_path, ())},
        },
        problems={},
        backend_paths={},
        credential_paths={},
        references={},
        catalog_path=tmp_path / "models.json",
    )
    items = mh_migration._opencode_items(
        home=tmp_path,
        mask_credential=lambda s: "***",
        project_roots=(),
        persisted=persisted,
    )
    assert any(item.proposed_action == "reauth" and item.notes_key == "settings.models.migration.blocked.credential" for item in items)

    # Commit B: V2 + Hub overlay builds a valid V2 launch spec with V2 providers, transport=http, and policies
    fake_bin = tmp_path / "opencode"
    fake_bin.write_text("#!/bin/sh\necho 2.0.32\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(oc_client_manager, "_probe_binary_version", lambda _b: "2.0.32")
    monkeypatch.setattr(oc_client_manager, "_binary_versions", {})
    inputs = oc_client_manager.read_launch_inputs(str(fake_bin), 0)
    overlay_bytes = json.dumps({
        "enabled_providers": ["avibe-openai"],
        "provider": {
            "avibe-openai": {
                "name": "Avibe OpenAI",
                "npm": "@ai-sdk/openai",
                "options": {"baseURL": "http://127.0.0.1:19999/v1", "apiKey": "hub-tok"},
                "models": {
                    "openai/gpt-5": {
                        "id": "openai/gpt-5",
                        "name": "GPT-5",
                        "headers": {"x-avibe-opencode-route": "{\"source_id\":\"s1\"}"},
                    }
                },
            }
        },
    }).encode()
    overlay = SimpleNamespace(
        provider_ids=("avibe-openai",),
        content=overlay_bytes,
        content_hash=hashlib.sha256(overlay_bytes).hexdigest(),
    )
    hub_spec = oc_client_manager.compute_launch_spec(inputs, overlay)
    assert hub_spec.protocol == PROTOCOL_V2
    assert hub_spec.binary_version == "2.0.32"
    # Second pass in _launch_environment with v2_plugin_dir stays idempotent (no duplicate policies/plugins).
    second_pass = json.loads(
        managed_opencode_runtime_config_content(
            hub_spec.overlay_inline_content,
            opencode_version="2.0.32",
            v2_plugin_dir="/tmp/fake-v2-plugin",
        )
    )
    assert second_pass["providers"]["avibe-openai"]["settings"]["transport"] == "http"
    assert second_pass["providers"]["avibe-openai"]["settings"]["baseURL"] == "http://127.0.0.1:19999/v1"
    assert second_pass["plugins"] == [{"package": "/tmp/fake-v2-plugin"}]
    assert second_pass["policies"].count({"action": "provider.use", "resource": "avibe-openai", "effect": "allow"}) == 1

    # Hub readiness check rejects Direct-mode marker when require_hub_mode=True
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir()
    workdir = str(tmp_path / "work")
    marker = ready_dir / f"{hashlib.sha256(workdir.encode()).hexdigest()}.json"
    marker.write_text(json.dumps({
        "plugin_id": "avibe-opencode-runtime-v2",
        "generation_id": "ocg_1",
        "directory": workdir,
        "canonical": workdir,
        "hub_mode": False,
    }))
    assert verify_v2_plugin_ready(ready_dir, generation_id="ocg_1", directories=(workdir,), require_hub_mode=False) is True
    assert verify_v2_plugin_ready(ready_dir, generation_id="ocg_1", directories=(workdir,), require_hub_mode=True) is False


def test_v2_config_layers_merge_for_default_config_and_direct_picker():
    """Contract: V2 /api/config list-of-layers response merges cleanly into effective config dict for default config and picker proof.
    Regression: Treating /api/config list response as empty dict breaks default model detection and V2 Direct picker verification.
    Gap: V1 /config returns a flat JSON object.
    """
    merged = OpenCodeV2ServerClient._merge_config_response([
        {"type": "directory", "path": "/cfg/opencode"},
        {
            "type": "document",
            "path": "/cfg/opencode/opencode.json",
            "info": {"model": {"providerID": "openai", "id": "gpt-5"}, "policies": [{"action": "a", "resource": "r", "effect": "deny"}]},
        },
        {
            "type": "document",
            "info": {
                "plugins": [{"package": "/gen/ocg_1.plugin"}],
                "policies": [{"action": "tool.use", "resource": "skill", "effect": "deny"}],
            },
        },
    ])
    assert merged["model"] == {"providerID": "openai", "id": "gpt-5"}
    assert merged["plugins"] == [{"package": "/gen/ocg_1.plugin"}]
    assert len(merged["policies"]) == 2


def test_native_fork_verifies_source_continuity_before_calling_fork_session():
    """Contract: Forking a session whose source has V2 continuity evidence on a downgraded V1 server fails loud before fork_session.
    Regression: get_or_create_session_id called fork_session without verifying source continuity, silently copying stale V1 history.
    Gap: Existing fork tests only exercised same-version forks without a saved V2 continuity checkpoint.
    """
    sessions, _ = _make_marker_sessions()
    write_continuity_checkpoint(
        sessions,
        "ses_src",
        "oc_src",
        protocol=PROTOCOL_V2,
        last_completed_message_id="msg_v2_only",
    )
    mgr = OpenCodeSessionManager(SimpleNamespace(sessions=sessions), "opencode")

    fork_calls: list[tuple] = []
    create_calls: list[tuple] = []

    class _DowngradedV1Server:
        protocol = PROTOCOL_V1

        async def list_messages(self, session_id, directory):
            return [{"info": {"id": "msg_v1_old", "role": "assistant"}}]

        async def fork_session(self, *args, **kwargs):
            fork_calls.append((args, kwargs))
            return {"id": "oc_child_bad"}

        async def create_session(self, *args, **kwargs):
            create_calls.append((args, kwargs))
            return {"id": "oc_child_bad"}

    req = _make_wb_request(
        "hello from child",
        base_session_id="ses_child",
        platform_specific={
            "agent_session_id": "ses_child",
            "agent_session_target": {
                "id": "ses_child",
                "agent_backend": "opencode",
                "native_session_fork": {
                    "source_session_id": "ses_src",
                    "source_native_session_id": "oc_src",
                    "source_backend": "opencode",
                },
            },
        },
    )

    with pytest.raises(OpenCodeHistoryContinuityError) as exc_info:
        asyncio.run(mgr.get_or_create_session_id(req, _DowngradedV1Server()))
    assert exc_info.value.reason == "downgrade"
    assert fork_calls == []
    assert create_calls == []


def test_failed_native_turn_persists_continuity_checkpoint(monkeypatch):
    """Contract: A failed terminal native turn records continuity evidence before returning so a later downgrade cannot match an older V1 ID.
    Regression: run_prompt_poll returned early in the msg_error branch without calling _record_continuity_checkpoint.
    Gap: Existing continuity tests only covered successful terminal turns.
    """
    recorded: list[tuple] = []
    sessions, _ = _make_marker_sessions()

    class _FakeV2Server:
        protocol = PROTOCOL_V2

        async def list_messages(self, session_id, directory, *, stop_at_ids=None):
            return [
                {
                    "info": {
                        "id": "msg_v2_failed",
                        "role": "assistant",
                        "time": {"created": 1000, "completed": 2000},
                        "error": {"name": "APIError", "data": {"message": "upstream boom"}},
                    },
                    "parts": [],
                }
            ]

    monkeypatch.setattr("modules.agents.opencode.poll_loop.emit_backend_failure", AsyncMock())

    loop = OpenCodePollLoop(
        _make_poll_agent(sessions, on_record=lambda sid, oid, srv, mid: recorded.append((sid, oid, srv.protocol, mid)))
    )
    final_text, should_emit = asyncio.run(
        loop.run_prompt_poll(
            request=_make_wb_request("run tool"),
            server=_FakeV2Server(),
            session_id="oc_1",
            baseline_message_ids={"msg_v1_old"},
            model_dict=None,
            reasoning_effort=None,
        )
    )
    assert (final_text, should_emit) == (None, False)
    assert recorded == [("ses_wb", "oc_1", PROTOCOL_V2, "msg_v2_failed")]


def test_v2_plugin_rejects_expired_direct_and_inherited_caller_bindings(tmp_path):
    """Contract: V2 plugin resolveBinding rejects expired direct and parent bindings and never climbs past a session's own expired binding.
    Regression: V2 plugin checked only generation_id and ignored expires_at.
    Gap: Existing caller-context plugin tests only checked active unexpired entries.
    """
    import os
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node runtime unavailable")

    from modules.agents.opencode.v2_client import V2_PLUGIN_SOURCE

    plugin_path = tmp_path / "index.mjs"
    plugin_path.write_text(V2_PLUGIN_SOURCE, encoding="utf-8")
    bindings_path = tmp_path / "bindings.json"
    bindings_path.write_text(
        json.dumps(
            {
                "sessions": {
                    "ses_parent_active": {
                        "generation_id": "ocg_1",
                        "expires_at": "2099-01-01T00:00:00+00:00",
                        "env": {"AVIBE_SESSION_ID": "ses_parent_active"},
                    },
                    "ses_direct_expired": {
                        "generation_id": "ocg_1",
                        "expires_at": "2020-01-01T00:00:00+00:00",
                        "env": {"AVIBE_SESSION_ID": "ses_direct_expired"},
                    },
                    "ses_parent_expired": {
                        "generation_id": "ocg_1",
                        "expires_at": "2020-01-01T00:00:00+00:00",
                        "env": {"AVIBE_SESSION_ID": "ses_parent_expired"},
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    harness = tmp_path / "run.mjs"
    harness.write_text(
        f"""
import plugin from {json.dumps(plugin_path.as_uri())};
const shellHooks = {{}};
const parents = {{
  ses_direct_expired: "ses_parent_active",
  ses_child_of_expired: "ses_parent_expired",
  ses_child_of_active: "ses_parent_active",
}};
const ctx = {{
  location: {{ directory: {json.dumps(str(tmp_path))} }},
  tool: {{
    transform: async () => {{}},
  }},
  skill: {{
    transform: async () => {{}},
  }},
  session: {{
    hook: async () => {{}},
    get: async ({{ sessionID }}) => ({{ id: sessionID, parentID: parents[sessionID] || "" }}),
  }},
  shell: {{
    hook: async (name, fn) => {{ shellHooks[name] = fn; }},
  }},
}};
await plugin.setup(ctx);
async function probe(sessionID) {{
  const event = {{ sessionID, env: {{ OPENCODE_SERVER_PASSWORD: "secret-should-scrub" }} }};
  try {{
    await shellHooks["create.before"](event);
    return {{ blocked: false, env: event.env }};
  }} catch (err) {{
    return {{ blocked: true, error: String(err && err.message || err), env: event.env }};
  }}
}}
console.log(JSON.stringify({{
  direct_expired: await probe("ses_direct_expired"),
  child_of_expired: await probe("ses_child_of_expired"),
  child_of_active: await probe("ses_child_of_active"),
}}));
""",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "AVIBE_OPENCODE_CALLER_CONTEXT_PATH": str(bindings_path),
        "AVIBE_OPENCODE_GENERATION_ID": "ocg_1",
        "AVIBE_OPENCODE_PLUGIN_READY_DIR": str(tmp_path / "ready"),
        "AVIBE_OPENCODE_MODEL_HUB": "0",
    }
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True, env=env, timeout=15)
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout.strip())
    assert res["direct_expired"]["blocked"] is True
    assert res["direct_expired"]["env"] == {}
    assert res["child_of_expired"]["blocked"] is True
    assert res["child_of_expired"]["env"] == {}
    assert res["child_of_active"] == {"blocked": False, "env": {"AVIBE_SESSION_ID": "ses_parent_active"}}


def test_steering_and_reconcile_pass_turn_boundary_and_check_inbox():
    """Contract: steer_active_turn and reconcile_steer_attempt bound V2 list_messages reads to the active turn boundary and check V2 inbox before unbounded scans.
    Regression: Calling server.list_messages without stop_at_ids hit the 50-page cap on >10k-row V2 sessions.
    Gap: Existing steering tests used small histories where unbounded list_messages never hit the page cap.
    """
    from core.services.agent_steering import SteerOutcome, SteerRequest
    from modules.agents.opencode.agent import OpenCodeAgent, _OpenCodeSteerState

    observed_stop_ids: list[set[str] | None] = []
    prompt_calls: list[dict] = []

    class _BoundedV2Server:
        protocol = PROTOCOL_V2

        def __init__(self, *, inbox_hit: str | None = None):
            self.inbox_hit = inbox_hit

        async def list_messages(self, session_id, directory, *, stop_at_ids=None):
            observed_stop_ids.append(stop_at_ids)
            if not stop_at_ids:
                raise RuntimeError("unbounded history read exceeded page cap")
            return [{"info": {"id": "msg_baseline", "role": "assistant"}, "parts": []}]

        async def get_session_status(self, session_id, directory):
            return {"type": "busy"}

        async def prompt_async(self, **kwargs):
            prompt_calls.append(kwargs)

        async def find_pending_attempt(self, session_id, directory, attempt_id):
            return self.inbox_hit

    async def _run():
        agent = OpenCodeAgent.__new__(OpenCodeAgent)
        agent.name = "opencode"
        polls = {
            "oc_1": _make_wb_poll(baseline_message_ids=["msg_stored"]),
            "oc_other": _make_wb_poll("oc_other", baseline_message_ids=["msg_other"]),
        }
        store = SimpleNamespace(get_active_poll=polls.get, get_all_active_polls=Mock(return_value=polls))
        agent.sessions = SessionsFacade(store)
        agent._user_stopped_sessions = set()
        agent._settling_request_tasks = set()
        agent._session_manager = SimpleNamespace(
            get_request_session=lambda _base: ("oc_1", "/tmp/work", "avibe::ses_1")
        )
        task = asyncio.create_task(asyncio.sleep(10))
        try:
            server = _BoundedV2Server(inbox_hit=None)
            state = _OpenCodeSteerState(
                task=task,
                base_session_id="ses_1",
                target_session_id="ses_1",
                logical_turn_id="turn_1",
                native_session_id="oc_1",
                directory="/tmp/work",
                agent=None,
                model=None,
                reasoning_effort=None,
                system=None,
                baseline_message_ids={"msg_baseline"},
                generation=server,
            )
            agent._active_requests = {"ses_1": task}
            agent._steering_states = {"ses_1": state}
            agent._session_generations = {"ses_1": server}
            agent._runtime = SimpleNamespace(current=lambda: server)
            agent.render_input = lambda text, _meta=None: text

            target = SimpleNamespace(
                base_session_id="ses_1",
                agent_request=SimpleNamespace(base_session_id="ses_1"),
            )
            req = SteerRequest(
                target_session_id="ses_1",
                expected_logical_turn_id="turn_1",
                expected_native_turn_id=state.native_turn_id,
                text="keep going",
                attempt_id="atm_1234567890abcdef1234567890abcdef",
            )
            res = await agent.steer_active_turn(req, target)
            assert res.outcome is SteerOutcome.ACCEPTED
            assert observed_stop_ids == [{"msg_baseline"}]
            assert len(prompt_calls) == 1

            # Reconcile with history bounded by baseline_message_ids (no unbounded cap error)
            rec = await agent.reconcile_steer_attempt(req, target)
            assert rec.outcome is SteerOutcome.UNKNOWN
            assert rec.reason == "untrusted_attempt_evidence"
            assert observed_stop_ids[-1] == {"msg_baseline"}

            # With no in-memory state, only this session's persisted boundary is relevant.
            agent._steering_states.clear()
            await agent.reconcile_steer_attempt(req, target)
            assert observed_stop_ids[-1] == {"msg_stored"}
            store.get_all_active_polls.assert_not_called()

            # Reconcile when attempt is queued in V2 inbox returns ACCEPTED without needing unbounded history
            server.inbox_hit = "inb_123"
            rec_inbox = await agent.reconcile_steer_attempt(req, target)
            assert rec_inbox.outcome is SteerOutcome.ACCEPTED
            assert rec_inbox.reason == "native_attempt_inbox_found"
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(_run())


def test_configured_opencode_provider_ids_consumes_v2_connections_and_v2_settings(tmp_path, monkeypatch):
    """Contract: Direct /api/opencode/options and Settings share V2 active connection mapping (via integrationID) and recognize V2 providers.*.settings without trusting stale V1 connected lists.
    Regression: _configured_opencode_provider_ids ignored V2 connections and dropped the only connected provider; config readers ignored V2 providers.*.settings.
    Gap: Existing provider-filter tests only exercised V1 auth.json and provider.*.options shapes.
    """
    from vibe.api import (
        _active_v2_connection_map,
        _configured_opencode_provider_ids,
        _read_opencode_config_api_key,
        _read_opencode_config_api_key_provider_ids,
    )
    from vibe.opencode_config import read_opencode_custom_providers, read_opencode_provider_base_url

    # V2 active connection mapped by both direct id and integrationID
    v2_providers_raw = {
        "all": [
            {"id": "openai", "integrationID": "openai", "connected": True, "models": {"m": {"id": "m"}}},
            {"id": "openai-alias", "integrationID": "openai", "connected": True, "models": {"m2": {"id": "m2"}}},
            {"id": "anthropic", "integrationID": "anthropic", "connected": False, "models": {"c": {"id": "c"}}},
        ],
        "connected": ["openai", "openai-alias"],
        "connections": {
            "openai": {"connected": True, "auth_type": "oauth"},
            "anthropic": {"connected": False, "auth_type": None},
        },
    }
    assert set(_active_v2_connection_map(v2_providers_raw)) == {"openai", "openai-alias"}
    assert _configured_opencode_provider_ids(providers_raw=v2_providers_raw, auth_entries={}) == {
        "openai",
        "openai-alias",
    }

    # Plain stale V1 connected list without connections or auth.json is still NOT trusted
    v1_stale_raw = {
        "all": [{"id": "openai", "models": {"m": {"id": "m"}}}],
        "connected": ["openai"],
    }
    assert _active_v2_connection_map(v1_stale_raw) == {}
    assert _configured_opencode_provider_ids(providers_raw=v1_stale_raw, auth_entries={}) == set()

    # V2-only opencode.json using providers.*.settings (no legacy provider block)
    fake_home = _setup_isolated_home(
        tmp_path,
        monkeypatch,
        "home",
        {
            "providers": {
                "my-custom-v2": {
                    "name": "My V2 Proxy",
                    "package": "@ai-sdk/openai-compatible",
                    "settings": {
                        "baseURL": "http://127.0.0.1:8080/v1",
                        "apiKey": "sk-v2-only-fixture-key",
                    },
                    "models": {"m1": {"modelID": "m1"}},
                }
            }
        },
    )

    assert asyncio.run(_read_opencode_config_api_key_provider_ids()) == {"my-custom-v2"}
    assert asyncio.run(_read_opencode_config_api_key("my-custom-v2")) == "sk-v2-only-fixture-key"
    assert read_opencode_provider_base_url("my-custom-v2", home=fake_home) == "http://127.0.0.1:8080/v1"
    assert set(read_opencode_custom_providers(home=fake_home)) == {"my-custom-v2"}


def test_synthetic_reconciliation_failure_never_overwrites_continuity_checkpoint(monkeypatch):
    """Contract: Continuity checkpoints persist only real native OpenCode message IDs and retain earlier valid evidence on synthetic reconciliation failures.
    Regression: Failed terminal turns persisted fabricated `avibe-status-reconciliation:<sid>` IDs, permanently breaking subsequent continuation/fork verification.
    Gap: Existing failed-turn tests only used real native message IDs.
    """
    sessions, _ = _make_marker_sessions()

    write_continuity_checkpoint(
        sessions, "ses_wb", "oc_1", protocol=PROTOCOL_V2, last_completed_message_id="msg_v2_valid_prev"
    )
    # Direct write of synthetic ID is rejected, retaining earlier valid checkpoint
    write_continuity_checkpoint(
        sessions, "ses_wb", "oc_1", protocol=PROTOCOL_V2, last_completed_message_id="avibe-status-reconciliation:oc_1"
    )
    assert read_continuity_checkpoint(sessions, "ses_wb", "oc_1")["last_completed_message_id"] == "msg_v2_valid_prev"

    monkeypatch.setattr("modules.agents.opencode.poll_loop.emit_backend_failure", AsyncMock())
    monkeypatch.setattr("modules.agents.opencode.poll_loop.emit_output", AsyncMock())

    class _SynthServer:
        protocol = PROTOCOL_V2

        def __init__(self, msgs):
            self.msgs = msgs

        async def list_messages(self, session_id, directory, *, stop_at_ids=None):
            return list(self.msgs)

    synth_error = {
        "info": {
            "id": "avibe-status-reconciliation:oc_1",
            "role": "assistant",
            "time": {"created": 2000, "completed": 2000},
            "error": {"name": "Error", "data": {"message": "status lost"}},
        },
        "parts": [],
    }
    loop = OpenCodePollLoop(_make_poll_agent(sessions))

    # Case 1 (live): only baseline + synthetic error -> retains earlier valid checkpoint
    asyncio.run(
        loop.run_prompt_poll(
            request=_make_wb_request(),
            server=_SynthServer([{"info": {"id": "msg_v2_valid_prev", "role": "assistant"}, "parts": []}, synth_error]),
            session_id="oc_1",
            baseline_message_ids={"msg_v2_valid_prev"},
            model_dict=None,
            reasoning_effort=None,
        )
    )
    assert read_continuity_checkpoint(sessions, "ses_wb", "oc_1")["last_completed_message_id"] == "msg_v2_valid_prev"

    # Case 2 (restored): post-baseline native user message + synthetic error -> persists real native message ID, not synthetic
    poll = _make_wb_poll("oc_1", baseline_message_ids=["msg_v2_valid_prev"])
    asyncio.run(
        loop.run_restored_poll_loop(
            poll,
            _SynthServer([
                {"info": {"id": "msg_v2_valid_prev", "role": "assistant"}, "parts": []},
                {"info": {"id": "msg_v2_real_turn", "role": "user"}, "parts": [{"type": "text", "text": "run"}]},
                synth_error,
            ]),
        )
    )
    assert read_continuity_checkpoint(sessions, "ses_wb", "oc_1")["last_completed_message_id"] == "msg_v2_real_turn"


def test_opencode_config_writes_and_deletes_cover_v1_v2_and_mixed_namespaces(tmp_path, monkeypatch):
    """Contract: Upsert/delete helpers update and delete across V1, V2-only, and mixed V1+V2 namespaces with consistent effective readback and no stale secret resurrection.
    Regression: Write helpers mutated only legacy `provider.*.options` while readers preferred `providers.*.settings`, leaving old keys/baseURLs intact.
    Gap: Existing opencode_config tests only exercised V1 `provider.*.options`.
    """
    from vibe.api import _read_opencode_config_api_key, _read_opencode_config_api_key_provider_ids
    from vibe.opencode_config import (
        read_opencode_custom_providers,
        read_opencode_provider_base_url,
        read_opencode_provider_user_models,
        remove_opencode_custom_provider,
        remove_opencode_provider_api_key,
        remove_opencode_provider_base_url,
        remove_opencode_provider_model,
        upsert_opencode_custom_provider,
        upsert_opencode_provider_api_key,
        upsert_opencode_provider_base_url,
        upsert_opencode_provider_model,
    )

    for variant, initial_doc in (
        (
            "v2_only",
            {
                "providers": {
                    "custom-gw": {
                        "name": "Old V2",
                        "package": "@ai-sdk/openai-compatible",
                        "headers": {"X-Keep": "1"},
                        "settings": {"baseURL": "http://127.0.0.1:7001/v1", "apiKey": "sk-old-v2"},
                        "models": {"m-old": {"modelID": "m-old", "name": "m-old"}},
                    }
                }
            },
        ),
        (
            "mixed",
            {
                "provider": {
                    "custom-gw": {
                        "name": "Old V1",
                        "npm": "@ai-sdk/openai-compatible",
                        "options": {"baseURL": "http://127.0.0.1:7000/v1", "apiKey": "sk-old-v1"},
                        "models": {"m-old": {"id": "m-old", "name": "m-old"}},
                    }
                },
                "providers": {
                    "custom-gw": {
                        "name": "Old V2",
                        "package": "@ai-sdk/openai-compatible",
                        "headers": {"X-Keep": "1"},
                        "settings": {"baseURL": "http://127.0.0.1:7001/v1", "apiKey": "sk-old-v2"},
                        "models": {"m-old": {"modelID": "m-old", "name": "m-old"}},
                    }
                },
            },
        ),
    ):
        home = _setup_isolated_home(tmp_path, monkeypatch, variant, initial_doc)
        cfg_path = home / ".config" / "opencode" / "opencode.json"

        # Replace API key, baseURL, model, and custom provider metadata -> effective readback matches
        upsert_opencode_provider_api_key("custom-gw", "sk-new-key", home=home)
        upsert_opencode_provider_base_url("custom-gw", "http://127.0.0.1:9000/v1", home=home)
        upsert_opencode_provider_model("custom-gw", "m-new", home=home)
        upsert_opencode_custom_provider(
            "custom-gw", "Updated GW", "openai-compatible", "http://127.0.0.1:9001/v1", home=home
        )

        assert asyncio.run(_read_opencode_config_api_key("custom-gw")) == "sk-new-key"
        assert read_opencode_provider_base_url("custom-gw", home=home) == "http://127.0.0.1:9001/v1"
        assert "m-new" in read_opencode_provider_user_models("custom-gw", home=home)
        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved["providers"]["custom-gw"]["headers"] == {"X-Keep": "1"}

        # Delete key, baseURL, and model -> zero stale resurrection in either namespace
        remove_opencode_provider_api_key("custom-gw", home=home)
        remove_opencode_provider_base_url("custom-gw", home=home)
        remove_opencode_provider_model("custom-gw", "m-new", home=home)
        remove_opencode_provider_model("custom-gw", "m-old", home=home)

        assert asyncio.run(_read_opencode_config_api_key("custom-gw")) is None
        assert "custom-gw" not in asyncio.run(_read_opencode_config_api_key_provider_ids())
        assert read_opencode_provider_base_url("custom-gw", home=home) is None
        assert read_opencode_provider_user_models("custom-gw", home=home) == {}

        # Remove custom provider removes it from all namespaces
        remove_opencode_custom_provider("custom-gw", home=home)
        assert "custom-gw" not in read_opencode_custom_providers(home=home)


def test_normalize_v2_error_populates_data_message_with_redaction():
    """Contract: _normalize_v2_error populates data.message for string and top-level-message errors while preserving structured data and redacting secrets.
    Regression: _opencode_error_text and AgentAuthService read error.data.message, dropping V2 explanations when only error.message was set.
    Gap: Existing V2 normalization tests only checked errors that already carried data.message.
    """
    from modules.agents.opencode.poll_loop import _opencode_error_text
    from modules.agents.opencode.v2_client import _normalize_v2_error

    err_top = _normalize_v2_error(
        {"name": "APIError", "message": "401 Unauthorized: Authorization: Bearer sk-secret-12345"}
    )
    assert err_top is not None
    assert "401 Unauthorized" in err_top["data"]["message"]
    assert "sk-secret-12345" not in err_top["data"]["message"]
    assert "401 Unauthorized" in _opencode_error_text(err_top)

    err_str = _normalize_v2_error("rate limit exceeded at https://api.example.com/v1?key=secret")
    assert err_str is not None
    assert "rate limit exceeded" in err_str["data"]["message"]
    assert "key=secret" not in err_str["data"]["message"]
    assert "rate limit exceeded" in _opencode_error_text(err_str)

    err_structured = _normalize_v2_error(
        {"name": "APIError", "message": "top msg", "data": {"statusCode": 429, "isRetryable": True}}
    )
    assert err_structured is not None
    assert err_structured["data"]["statusCode"] == 429
    assert err_structured["data"]["isRetryable"] is True
    assert err_structured["data"]["message"] == "top msg"


def test_stopped_v2_turn_persists_continuity_evidence_across_mid_poll_pre_poll_and_restored_stop(monkeypatch):
    """Contract: Real native messages observed during polling or captured on explicit stop (mid-poll, pre-poll, restored) persist V2 continuity evidence before retiring the poll, while pre-write cancellation preserves any prior V1 checkpoint.
    Regression: Explicit /stop cancelled the poll and retired active_poll without writing a V2 continuity checkpoint, allowing a later V2->V1 downgrade to match an older V1 checkpoint.
    Gap: Existing continuity tests only covered completed and failed poll outcomes, not mid-poll or pre-poll /stop.
    """
    polls: dict[str, ActivePollInfo] = {}
    sessions, _ = _make_marker_sessions(polls)

    # Seed an older V1 checkpoint on oc_1.
    write_continuity_checkpoint(
        sessions, "ses_wb", "oc_1", protocol=PROTOCOL_V1, last_completed_message_id="msg_v1_old"
    )

    # 1) Mid-poll stop: poll iter 1 observes an in-progress V2 user/tool message, then cancels before settling.
    polled = asyncio.Event()

    class _MidPollV2Server:
        protocol = PROTOCOL_V2

        async def list_messages(self, session_id, directory, *, stop_at_ids=None):
            polled.set()
            return [
                {"info": {"id": "msg_v1_old", "role": "assistant"}, "parts": []},
                {"info": {"id": "msg_v2_mid", "role": "user"}, "parts": [{"type": "text", "text": "go"}]},
            ]

    async def _run_mid_poll_stop():
        loop = OpenCodePollLoop(_make_poll_agent(sessions))
        task = asyncio.create_task(
            loop.run_prompt_poll(
                request=_make_wb_request("go"),
                server=_MidPollV2Server(),
                session_id="oc_1",
                baseline_message_ids={"msg_v1_old"},
                model_dict=None,
                reasoning_effort=None,
            )
        )
        await asyncio.wait_for(polled.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run_mid_poll_stop())
    cp = read_continuity_checkpoint(sessions, "ses_wb", "oc_1")
    assert cp is not None and cp["protocol"] == PROTOCOL_V2 and cp["last_completed_message_id"] == "msg_v2_mid"
    with pytest.raises(OpenCodeHistoryContinuityError):
        verify_session_continuity(
            sessions,
            "ses_wb",
            "oc_1",
            SimpleNamespace(protocol=PROTOCOL_V1),
            [{"info": {"id": "msg_v1_old", "role": "assistant"}, "parts": []}],
        )

    # Neither the pre-stop snapshot nor retention check should enumerate other sessions.
    sessions.get_all_active_polls = lambda: pytest.fail("Stop enumerated all active polls")
    # 2) Explicit /stop BEFORE first poll and restored /stop via handle_stop capture V2 evidence before retiring poll.
    monkeypatch.setattr("modules.agents.opencode.agent.emit_output", AsyncMock())

    for case_name, target_oc_id, new_msg_id, is_restored, has_poll in (
        ("pre_poll_live_stop", "oc_pre", "msg_v2_pre_poll", False, True),
        ("restored_stop", "oc_restored", "msg_v2_restored", True, True),
        ("pre_write_no_poll", "oc_prewrite", "msg_v1_old", False, False),
    ):
        write_continuity_checkpoint(
            sessions, "ses_wb", target_oc_id, protocol=PROTOCOL_V1, last_completed_message_id="msg_v1_old"
        )
        polls.clear()
        if has_poll:
            polls[target_oc_id] = _make_wb_poll(target_oc_id, baseline_message_ids=["msg_v1_old"])

        aborted: list[str] = []

        class _StopV2Server:
            protocol = PROTOCOL_V2

            async def abort_session(self, sid, directory):
                aborted.append(sid)
                return True

            async def mark_run_inactive(self, sid):
                return None

            async def list_messages(self, session_id, directory, *, stop_at_ids=None):
                msgs = [{"info": {"id": "msg_v1_old", "role": "assistant"}, "parts": []}]
                if new_msg_id != "msg_v1_old":
                    msgs.append({"info": {"id": new_msg_id, "role": "user"}, "parts": [{"type": "text", "text": "x"}]})
                return msgs

        agent = OpenCodeAgent.__new__(OpenCodeAgent)
        agent.name = "opencode"
        agent.controller = SimpleNamespace(config=SimpleNamespace(language="en"))
        agent.sessions = sessions
        agent._user_stopped_sessions = set()
        agent._steering_states = {}
        agent._session_generations = {"ses_wb": _StopV2Server()}
        agent._schedule_reap = lambda: None
        lock = asyncio.Lock()
        agent._session_manager = SimpleNamespace(
            get_session_lock=lambda _b: lock,
            get_request_session=lambda _b: (target_oc_id, "/tmp/work", "avibe::ses_wb"),
            get_agent_session_id=lambda _b: (None if is_restored else "ses_wb"),
        )

        async def _run_stop_case():
            task = asyncio.create_task(asyncio.Event().wait())
            agent._active_requests = {"ses_wb": task}
            req = _make_wb_request("/stop", platform_specific={} if is_restored else {"agent_session_id": "ses_wb"})
            assert await agent.handle_stop(req) is True, case_name

        asyncio.run(_run_stop_case())
        assert aborted == [target_oc_id], case_name
        cp_after = read_continuity_checkpoint(sessions, "ses_wb", target_oc_id)
        if has_poll:
            assert cp_after["protocol"] == PROTOCOL_V2, case_name
            assert cp_after["last_completed_message_id"] == new_msg_id, case_name
            assert target_oc_id not in polls, case_name
        else:
            # Cancelled before add_active_poll: must NOT fabricate a V2 checkpoint from old V1 messages.
            assert cp_after["protocol"] == PROTOCOL_V1, case_name
            assert cp_after["last_completed_message_id"] == "msg_v1_old", case_name


def test_v2_list_variants_normalize_across_user_overlay_picker_and_settings(tmp_path, monkeypatch):
    """Contract: V2 list-shaped model variants in opencode.json normalize to dict variants across picker overlay, reasoning options, user model reads, and Settings catalog without misclassifying built-in overrides as user_managed.
    Regression: The picker and Settings catalogs forwarded raw V2 list variants, causing _find_model_variants and Settings to drop custom variants and fall back to low/medium/high.
    Gap: Existing variant tests only used V1 dict-shaped variants in opencode.json.
    """
    from modules.agents.opencode.utils import build_reasoning_effort_options
    from vibe import api
    from vibe.opencode_config import read_opencode_provider_user_models

    home = _setup_isolated_home(
        tmp_path,
        monkeypatch,
        "v2_variants_home",
        {
            "providers": {
                "openai": {
                    "settings": {"apiKey": "sk-v2-var"},
                    "models": {
                        "gpt-5-builtin": {
                            "variants": [{"id": "none"}, {"id": "ultra"}],
                        },
                        "gpt-5-custom": {
                            "modelID": "gpt-5-custom",
                            "name": "gpt-5-custom",
                            "variants": [{"id": "none"}, {"id": "ultra"}],
                            "vibe_remote": {"user_model": True},
                        },
                    },
                }
            }
        },
    )

    # 1) Direct overlay + reasoning picker options expose exact ["none", "ultra"], NOT fallback low/medium/high.
    user_model_index = api._opencode_user_model_index(asyncio.run(api._read_opencode_user_config()).providers)
    assert set(user_model_index["openai"]["gpt-5-builtin"]["variants"].keys()) == {"none", "ultra"}
    live_catalog = {
        "providers": [
            {
                "id": "openai",
                "name": "OpenAI",
                "models": {
                    "gpt-5-builtin": {
                        "id": "gpt-5-builtin",
                        "name": "GPT-5 Builtin",
                        "variants": {"low": {}, "high": {}},
                    }
                },
            }
        ],
        "default": {},
    }
    merged = api._merge_opencode_user_models(live_catalog, user_model_index)
    options = build_reasoning_effort_options(merged, "openai/gpt-5-builtin")
    option_values = [opt["value"] for opt in options if opt.get("value") and opt["value"] != "__default__"]
    assert option_values == ["none", "ultra"]

    # 2) read_opencode_provider_user_models keeps dict variants and excludes built-in overrides.
    user_models = read_opencode_provider_user_models("openai", home=home)
    assert list(user_models.keys()) == ["gpt-5-custom"]
    assert set(user_models["gpt-5-custom"]["variants"].keys()) == {"none", "ultra"}

    # 3) Settings _get_opencode_providers_async surfaces normalized reasoning_efforts and exact user_managed flags.
    class _FakeServer:
        async def get_providers(self):
            return {
                "all": [{"id": "openai", "name": "OpenAI", "connected": True, "integrationID": "openai"}],
                "connected": ["openai"],
                "connections": {},
            }

        async def get_available_models(self, _cwd):
            return live_catalog

        get_native_available_models = get_available_models

        async def get_provider_auth(self):
            return {"openai": [{"type": "api", "label": "API Key"}]}

    async def _fake_lease(_purpose):
        return SimpleNamespace(server=_FakeServer(), release=lambda: asyncio.sleep(0))

    monkeypatch.setattr(api, "_opencode_lease", _fake_lease)
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(agents=SimpleNamespace(opencode=SimpleNamespace())))

    settings_res = asyncio.run(api._get_opencode_providers_async())
    assert settings_res["ok"] is True
    openai_row = next(p for p in settings_res["providers"] if p["id"] == "openai")
    entries_by_id = {m["id"]: m for m in openai_row["model_entries"]}
    assert entries_by_id["gpt-5-builtin"]["reasoning_efforts"] == ["none", "ultra"]
    assert entries_by_id["gpt-5-builtin"]["user_managed"] is False
    assert entries_by_id["gpt-5-custom"]["reasoning_efforts"] == ["none", "ultra"]
    assert entries_by_id["gpt-5-custom"]["user_managed"] is True


def test_v2_aliased_provider_auth_resolution_and_shared_integration_guard(tmp_path, monkeypatch):
    """Contract: V2 auth/OAuth/removal resolve provider_id -> integrationID via /api/provider, never revoke a shared integration from an alias, and leave unrelated credentials untouched.
    Regression: _has_v2_opencode_credential_for and remove_provider_auth matched raw provider_id against integrationID, failing on aliased providers or risking cross-provider revocation.
    Gap: Existing V2 auth tests only used provider_id == integrationID without aliases or shared integrations.
    """
    from types import SimpleNamespace
    from config.v2_config import V2Config
    from vibe import api

    config = V2Config.default()
    config.model_hub.agents["opencode"].mode = "direct"
    config.save()

    state: dict = {
        "providers": [
            {"id": "openai-alias", "name": "OpenAI Alias", "integrationID": "openai"},
            {"id": "anthropic", "name": "Anthropic", "integrationID": "anthropic"},
        ],
        "credentials": [
            {"id": "cred_openai", "integrationID": "openai", "type": "oauth"},
            {"id": "cred_anthropic", "integrationID": "anthropic", "type": "api"},
        ],
        "calls": [],
    }

    async def handle_providers(_req):
        return web.json_response({"data": list(state["providers"])})

    async def handle_integrations(_req):
        return web.json_response(
            {
                "data": [
                    {
                        "id": "openai",
                        "methods": [{"id": "oauth-main", "type": "oauth", "label": "OpenAI OAuth"}],
                    }
                ]
            }
        )

    async def handle_connect_key(req):
        state["calls"].append(("key", req.match_info["iid"]))
        return web.json_response({"data": {"ok": True}})

    async def handle_oauth_start(req):
        state["calls"].append(("oauth_start", req.match_info["iid"]))
        return web.json_response(
            {"data": {"attemptID": "att_alias_1", "url": "https://auth.example/alias", "mode": "code"}}
        )

    async def handle_oauth_complete(req):
        state["calls"].append(("oauth_complete", req.match_info["iid"], req.match_info["aid"]))
        return web.json_response({"data": {"status": "complete"}})

    async def handle_oauth_cancel(req):
        state["calls"].append(("oauth_cancel", req.match_info["iid"], req.match_info["aid"]))
        return web.Response(status=204)

    async def handle_credentials(_req):
        return web.json_response({"data": list(state["credentials"])})

    async def handle_delete_credential(req):
        cid = req.match_info["cid"]
        state["calls"].append(("delete_cred", cid))
        state["credentials"] = [c for c in state["credentials"] if c["id"] != cid]
        return web.Response(status=204)

    routes = [
        ("GET", "/api/provider", handle_providers),
        ("GET", "/api/integration", handle_integrations),
        ("POST", "/api/integration/{iid}/connect/key", handle_connect_key),
        ("POST", "/api/integration/{iid}/connect/oauth", handle_oauth_start),
        ("POST", "/api/integration/{iid}/connect/oauth/{aid}/complete", handle_oauth_complete),
        ("DELETE", "/api/integration/{iid}/connect/oauth/{aid}", handle_oauth_cancel),
        ("GET", "/api/credential", handle_credentials),
        ("DELETE", "/api/credential/{cid}", handle_delete_credential),
    ]

    home = _setup_isolated_home(tmp_path, monkeypatch, "v2_alias_home")
    monkeypatch.setattr(api, "_config_recovery_message", lambda: None)
    monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": True})
    monkeypatch.setattr(api, "_clear_opencode_default_provider_if", lambda _p: None)
    monkeypatch.setattr(
        "modules.agents.opencode.v2_client.read_v2_credential_metadata_sync",
        lambda *_a, **_k: [
            {"id": c["id"], "integration_id": c["integrationID"], "auth_type": c["type"]}
            for c in state["credentials"]
        ],
    )

    async def _run():
        async with _v2_client_server(routes) as (client, _base_url, _port):
            async def _fake_lease(_purpose):
                return SimpleNamespace(server=client, release=lambda: asyncio.sleep(0))

            monkeypatch.setattr(api, "_opencode_lease", _fake_lease)

            # 1) Sole alias resolves integrationID across auth discovery, key connect, OAuth lifecycle, and deletion.
            auth_map = await client.get_provider_auth()
            assert "openai-alias" in auth_map and auth_map["openai-alias"][0]["methodID"] == "oauth-main"

            await client.set_api_key_auth("openai-alias", "sk-test")
            start = await client.start_provider_oauth("openai-alias", method=0)
            assert start["attemptID"] == "att_alias_1"
            await client.wait_provider_oauth("openai-alias", attempt_id="att_alias_1", code="123")
            await client.cancel_provider_oauth("openai-alias", "att_alias_1")
            assert ("key", "openai") in state["calls"]
            assert ("oauth_start", "openai") in state["calls"]
            assert ("oauth_complete", "openai", "att_alias_1") in state["calls"]
            assert ("oauth_cancel", "openai", "att_alias_1") in state["calls"]

            # Filtered /api/provider omitting canonical "openai" (which exists in /api/integration)
            # must still block deleting openai's shared credential via the alias; disconnecting "openai"
            # directly succeeds.
            res_filtered_alias = await api.delete_opencode_provider_auth_async("openai-alias")
            assert res_filtered_alias["ok"] is False, res_filtered_alias
            assert {c["id"] for c in state["credentials"]} == {"cred_openai", "cred_anthropic"}

            res_direct = await api.delete_opencode_provider_auth_async("openai")
            assert res_direct["ok"] is True, res_direct
            assert [c["id"] for c in state["credentials"]] == ["cred_anthropic"]

            # 2) Shared alias (openai + openai-alias both -> openai): deleting alias MUST NOT revoke shared cred.
            state["providers"] = [
                {"id": "openai", "name": "OpenAI", "integrationID": "openai"},
                {"id": "openai-alias", "name": "OpenAI Alias", "integrationID": "openai"},
                {"id": "anthropic", "name": "Anthropic", "integrationID": "anthropic"},
            ]
            state["credentials"] = [
                {"id": "cred_openai", "integrationID": "openai", "type": "oauth"},
                {"id": "cred_anthropic", "integrationID": "anthropic", "type": "api"},
            ]
            res_shared = await api.delete_opencode_provider_auth_async("openai-alias")
            assert res_shared["ok"] is False, res_shared
            assert res_shared["message"].startswith(
                "Provider 'openai-alias' shares OpenCode integration 'openai' with openai;"
            )
            assert "fork boundary" not in res_shared["message"].lower()
            assert {c["id"] for c in state["credentials"]} == {"cred_openai", "cred_anthropic"}

            # 3) Shared alias WITH its own opencode.json apiKey: deletes ONLY its config key, preserves shared OAuth.
            cfg_path = home / ".config" / "opencode" / "opencode.json"
            cfg_path.write_text(
                json.dumps({"providers": {"openai-alias": {"settings": {"apiKey": "sk-alias-own"}}}}),
                encoding="utf-8",
            )
            res_own_key = await api.delete_opencode_provider_auth_async("openai-alias")
            assert res_own_key["ok"] is True, res_own_key
            assert {c["id"] for c in state["credentials"]} == {"cred_openai", "cred_anthropic"}
            assert await api._read_opencode_config_api_key("openai-alias") is None

            # 4) Disconnecting primary integrationID ("openai") directly removes cred_openai, preserves anthropic.
            res_primary = await api.delete_opencode_provider_auth_async("openai")
            assert res_primary["ok"] is True, res_primary
            assert [c["id"] for c in state["credentials"]] == ["cred_anthropic"]

    asyncio.run(_run())


def test_restore_active_polls_delivers_completed_v2_turn_with_moved_checkpoint_and_separates_boundary_from_checkpoint(
    monkeypatch,
):
    """Contract: restore_active_polls reads back to the pre-turn baseline (separate from moved-forward or older continuity checkpoints) and delivers an idle completed V2 turn exactly once without calling reconcile_start_attempt_not_written.
    Regression: _verify_restored_poll_messages stopped at a moved-forward assistant checkpoint, hiding the turn's user message (with delivery_start_attempt_id) and causing restore_active_polls to discard the completed reply as not written.
    Gap: Existing restore tests did not exercise an idle completed V2 turn whose continuity checkpoint moved forward during polling, an empty first-turn baseline, or a checkpoint older than the baseline.
    """
    from tests.opencode_generation_fakes import serve_opencode_agent

    attempt_id = "atm_" + ("a1b2c3d4" * 4)
    attempt_msg_id = "msg_" + ("a1b2c3d4" * 4)

    for case_name, baseline_ids, checkpoint_id, server_rows_asc, expected_reply in (
        (
            "moved_forward_checkpoint_subsequent_turn",
            ["msg_prev"],
            "msg_asst_done",
            [
                {"id": "msg_prev", "type": "assistant", "time": {"created": 1000, "completed": 1001}, "content": [{"type": "text", "text": "prev"}]},
                {"id": attempt_msg_id, "type": "user", "time": {"created": 2000}, "text": "run", "metadata": {"avibeAttempt": attempt_id}},
                {"id": "msg_asst_done", "type": "assistant", "finish": "stop", "time": {"created": 2001, "completed": 2002}, "content": [{"type": "text", "text": "Restored V2 reply"}]},
            ],
            "Restored V2 reply",
        ),
        (
            "empty_baseline_first_turn",
            [],
            "msg_asst_first",
            [
                {"id": attempt_msg_id, "type": "user", "time": {"created": 2000}, "text": "first", "metadata": {"avibeAttempt": attempt_id}},
                {"id": "msg_asst_first", "type": "assistant", "finish": "stop", "time": {"created": 2001, "completed": 2002}, "content": [{"type": "text", "text": "First turn reply"}]},
            ],
            "First turn reply",
        ),
        (
            "checkpoint_older_than_baseline",
            ["msg_prev_2"],
            "msg_older_cp",
            [
                {"id": "msg_older_cp", "type": "assistant", "time": {"created": 900, "completed": 901}, "content": [{"type": "text", "text": "old"}]},
                {"id": "msg_prev_2", "type": "assistant", "time": {"created": 1000, "completed": 1001}, "content": [{"type": "text", "text": "prev2"}]},
                {"id": attempt_msg_id, "type": "user", "time": {"created": 2000}, "text": "run", "metadata": {"avibeAttempt": attempt_id}},
                {"id": "msg_asst_done", "type": "assistant", "finish": "stop", "time": {"created": 2001, "completed": 2002}, "content": [{"type": "text", "text": "Older cp reply"}]},
            ],
            "Older cp reply",
        ),
    ):
        desc_rows = list(reversed(server_rows_asc))

        async def handle_messages(req, rows=desc_rows):
            # Return 1 row per page so pagination stops IMMEDIATELY at stop_at_ids and catches any premature stop!
            cursor = req.query.get("cursor")
            start = int(cursor) if cursor else 0
            page = rows[start : start + 1]
            next_idx = start + 1
            cursor_obj = {"next": str(next_idx)} if next_idx < len(rows) else {}
            return web.json_response({"data": page, "cursor": cursor_obj})

        async def handle_active(_req):
            return web.json_response({"data": {}})

        async def handle_inbox(_req):
            return web.json_response({"data": []})

        routes = [
            ("GET", "/api/session/oc_restore/message", handle_messages),
            ("GET", "/api/session/active", handle_active),
            ("GET", "/api/session/oc_restore/inbox", handle_inbox),
        ]

        async def _run_case():
            async with _v2_client_server(routes) as (client, _base_url, _port):
                poll = _make_wb_poll(
                    "oc_restore",
                    baseline_message_ids=baseline_ids,
                    extra_indicator={
                        "channel_id": "c1",
                        "user_id": "u1",
                        "opencode_generation_id": "ocg_test",
                        "delivery_start_attempt_id": attempt_id,
                    },
                )
                polls = {"oc_restore": poll}
                removed: list[str] = []
                not_written_calls: list[tuple] = []
                delivered: list[str] = []
                sessions, _ = _make_marker_sessions(polls, on_remove=removed.append)
                write_continuity_checkpoint(
                    sessions, "ses_wb", "oc_restore", protocol=PROTOCOL_V2, last_completed_message_id=checkpoint_id
                )

                from core.processing_indicator import ProcessingIndicatorService

                session_turns = SimpleNamespace(
                    reconcile_start_attempt_not_written=AsyncMock(side_effect=lambda *a, **k: not_written_calls.append((a, k)) or True),
                    restore_running=lambda *_a, **_k: None,
                )

                agent = OpenCodeAgent.__new__(OpenCodeAgent)
                agent.name = "opencode"
                controller = SimpleNamespace(
                    config=SimpleNamespace(language="en"),
                    session_turns=session_turns,
                    set_agent_status=lambda *_a, **_k: None,
                    agent_service=SimpleNamespace(agents={"opencode": agent}, _turn_gates={}),
                )
                controller.processing_indicator = ProcessingIndicatorService(controller)
                agent.controller = controller
                agent.sessions = sessions
                agent._poll_loop = OpenCodePollLoop(agent)
                lock = asyncio.Lock()
                agent._session_manager = SimpleNamespace(
                    get_session_lock=lambda _b: lock,
                    set_request_session=lambda *_a, **_k: None,
                    pop_request_session=lambda *_a, **_k: None,
                    get_request_session=lambda _b: ("oc_restore", "/tmp/work", "avibe::ses_wb"),
                    get_agent_session_id=lambda _b: "ses_wb",
                    set_agent_session_id=lambda *_a, **_k: None,
                )
                agent._active_requests = {}
                agent._user_stopped_sessions = set()
                agent._steering_states = {}
                agent._restored_poll_servers = {}
                agent._settling_request_tasks = set()
                agent._restore_lock = asyncio.Lock()
                agent._polls_awaiting_restore = set()
                agent._session_generations = {}

                async def _emit_result(_ctx, text, **_kw):
                    delivered.append(text)

                agent.emit_result_message = _emit_result
                agent._remove_ack_reaction = AsyncMock()
                monkeypatch.setattr("modules.agents.opencode.poll_loop.emit_output", AsyncMock())
                monkeypatch.setattr("modules.agents.opencode.agent.bind_caller_context_session", lambda *_a, **_k: False)
                monkeypatch.setattr("modules.agents.opencode.agent.unbind_caller_context_session", lambda *_a, **_k: False)

                client.generation_id = "ocg_test"
                client.active_run_sessions = {"oc_restore"}
                client.mark_run_active = AsyncMock()
                client.mark_run_inactive = AsyncMock()
                client.is_healthy = AsyncMock(return_value=True)
                client.ensure_directory_ready = AsyncMock()
                client.wait_for_migration = AsyncMock()
                client.caller_context_binding_path = lambda: None
                serve_opencode_agent(agent, client)

                restored = await agent.restore_active_polls()
                assert restored == 1, case_name
                if agent._active_requests:
                    await asyncio.gather(*agent._active_requests.values())

                assert not_written_calls == [], case_name
                assert delivered == [expected_reply], case_name
                assert "oc_restore" in removed, case_name

        asyncio.run(_run_case())


def test_v2_uncheckpointed_imported_history_establishes_bounded_baseline_across_control_rows_and_fails_closed_before_send(
    monkeypatch,
):
    """Contract: Uncheckpointed V2 sessions read the newest usable page across control rows without hitting the 50-page cap, fail closed if >50 pages of control rows or transport failure prevent establishing a baseline, and never submit prompt_async when baseline preflight fails.
    Regression: Resuming a >10,000-row V2 session with no checkpoint called unbounded list_messages, swallowed the cap error with empty baseline_message_ids, and submitted prompt_async anyway.
    Gap: Existing pagination tests always passed an explicit stop_at_ids and did not cover uncheckpointed large imported sessions or control-only top pages.
    """
    from modules.agents.opencode.server import list_session_messages

    page_calls: list[tuple[str, str | None]] = []

    async def handle_big_session(req):
        cursor = req.query.get("cursor")
        page_calls.append(("oc_big", cursor))
        page_idx = int(cursor) if cursor else 0
        if page_idx == 0:
            # Page 0: 200 pure control rows (idle complete / compaction) — zero usable user/assistant rows.
            rows = [{"id": f"ctl_{i}", "type": "idle", "outcome": "complete"} for i in range(200)]
            return web.json_response({"data": rows, "cursor": {"next": "1"}})
        if page_idx == 1:
            # Page 1: contains usable assistant + user messages, followed by 60 more historical pages.
            rows = [
                {"id": "msg_imported_newest", "type": "assistant", "finish": "stop", "time": {"created": 5000, "completed": 5001}, "content": [{"type": "text", "text": "imported"}]},
                {"id": "msg_imported_user", "type": "user", "time": {"created": 4999}, "text": "hi"},
            ]
            return web.json_response({"data": rows, "cursor": {"next": "2"}})
        # Pages 2..65: >10,000 historical rows.
        return web.json_response(
            {"data": [{"id": f"msg_old_{page_idx}", "type": "user", "text": "old"}], "cursor": {"next": str(page_idx + 1)}}
        )

    async def handle_ctrl_only(req):
        cursor = req.query.get("cursor")
        page_idx = int(cursor) if cursor else 0
        rows = [{"id": f"ctl_{page_idx}_{i}", "type": "compaction"} for i in range(5)]
        return web.json_response({"data": rows, "cursor": {"next": str(page_idx + 1)}})

    routes = [
        ("GET", "/api/session/oc_big/message", handle_big_session),
        ("GET", "/api/session/oc_ctrl_only/message", handle_ctrl_only),
    ]

    async def _run_http():
        async with _v2_client_server(routes) as (client, _base_url, _port):
            # 1) Uncheckpointed >10,000-row session with control-only page 0 -> stops on page 1 (2 requests total).
            tail_msgs = await list_session_messages(client, "oc_big", "/tmp/work", tail_only=True)
            assert [m["info"]["id"] for m in tail_msgs] == ["msg_imported_user", "msg_imported_newest"]
            assert len(page_calls) == 2

            # 2) Subsequent poll bounded by that baseline stops within 2 pages without scanning the 60 older pages.
            page_calls.clear()
            poll_msgs = await list_session_messages(
                client, "oc_big", "/tmp/work", stop_at_ids={"msg_imported_newest"}
            )
            assert [m["info"]["id"] for m in poll_msgs] == ["msg_imported_newest"]
            assert len(page_calls) == 2

            # 3) >50 pages of pure control rows with has_more=True fails closed rather than returning [].
            with pytest.raises(RuntimeError, match="exceeded pagination limit"):
                await list_session_messages(client, "oc_ctrl_only", "/tmp/work", tail_only=True)

    asyncio.run(_run_http())

    # 4) Preflight baseline failure in _run_turn on V2 with NO checkpoint -> MUST NOT call prompt_async or add_active_poll!
    prompt_calls: list[dict] = []
    added_polls: list[str] = []
    aborts: list[str] = []
    failures: list[str] = []

    class _FailingBaselineV2Server:
        protocol = PROTOCOL_V2
        generation_id = "ocg_v2"
        identity = None

        async def ensure_directory_ready(self, _d):
            return None

        def get_default_agent_from_config(self):
            return None

        def get_agent_reasoning_effort_from_config(self, _a):
            return None

        async def get_available_models(self, _d):
            return {"providers": [], "default": {}}

        async def list_messages(self, session_id, directory, *, stop_at_ids=None, tail_only=False):
            assert tail_only is True
            assert stop_at_ids is None
            raise RuntimeError("V2 baseline read failed")

        async def prompt_async(self, **kwargs):
            prompt_calls.append(kwargs)

        async def abort_session(self, sid, _d):
            aborts.append(sid)

    server = _FailingBaselineV2Server()
    agent = OpenCodeAgent.__new__(OpenCodeAgent)
    agent.name = "opencode"
    agent.controller = SimpleNamespace(
        config=SimpleNamespace(language="en", platform="avibe"),
        model_hub_runtime=None,
        get_opencode_overrides=lambda _ctx: (None, "openai/gpt-5", None),
    )
    agent.sessions = SimpleNamespace(
        get_agent_session_runtime_marker=lambda *_a, **_k: None,
        add_active_poll=lambda **kw: added_polls.append(kw.get("opencode_session_id", "")),
        remove_active_poll=lambda *_a, **_k: None,
    )
    agent._runtime = SimpleNamespace(
        acquire=lambda _spec: asyncio.sleep(0, result=SimpleNamespace(generation=SimpleNamespace(runtime=server))),
        release=lambda _b: asyncio.sleep(0),
    )
    agent._session_generations = {}
    agent._session_manager = SimpleNamespace(
        ensure_working_dir=lambda _d: asyncio.sleep(0),
        get_or_create_session_id=lambda _r, _s: asyncio.sleep(0, result="oc_v2_fail"),
        set_request_session=lambda *_a, **_k: None,
        set_agent_session_id=lambda *_a, **_k: None,
        get_agent_session_id=lambda _b: "ses_wb",
        pop_request_session=lambda *_a, **_k: None,
    )
    agent._prepare_launch = lambda _ctx: asyncio.sleep(
        0, result=(None, None, SimpleNamespace(), SimpleNamespace(default_provider=None, default_reasoning_effort=None))
    )
    agent._delete_ack = lambda _r: asyncio.sleep(0)
    agent._remove_ack_reaction = lambda _r, **_k: asyncio.sleep(0)
    agent.record_model_hub_native_failure = lambda *_a, **_k: asyncio.sleep(0)
    agent._resource_failure_for_server = lambda _s: None
    agent._resource_failure_suffix = lambda _f: ""
    agent._release_binding = lambda _b: asyncio.sleep(0)
    agent._stop_caller_context_binding_renewal = lambda _t: asyncio.sleep(0)

    async def _fake_emit_failure(_ctrl, _ctx, _backend, err_text, **_kw):
        failures.append(err_text)

    monkeypatch.setattr("modules.agents.opencode.agent.emit_backend_failure", _fake_emit_failure)

    req = _make_wb_request("hello")
    turn = SimpleNamespace(binding=None)
    asyncio.run(agent._run_turn(req, turn))

    assert prompt_calls == []
    assert added_polls == []
    assert aborts == []
    assert any("baseline" in f.lower() for f in failures)


def test_v2_prepare_turn_controls_writes_system_prompt_off_event_loop(tmp_path, monkeypatch):
    """Contract: Per-turn system prompt persistence and cleanup run off the controller asyncio loop.

    Regression: Synchronous write_atomic (with file+dir fsync) inside _prepare_turn_controls blocked the controller loop.
    Gap: Existing turn control tests checked file contents but never asserted off-loop thread execution.
    """
    import hashlib
    import threading

    import modules.agents.opencode.v2_client as v2_mod

    ready_dir = tmp_path / "ready"
    client = OpenCodeV2ServerClient(
        "http://127.0.0.1:1",
        auth_secret="test-secret",
        plugin_ready_dir=ready_dir,
    )
    loop_thread_ids: list[int] = []
    write_thread_ids: list[int] = []
    orig_write_atomic = v2_mod.write_atomic

    def _recording_write_atomic(path, content, **kwargs):
        write_thread_ids.append(threading.get_ident())
        return orig_write_atomic(path, content, **kwargs)

    monkeypatch.setattr(v2_mod, "write_atomic", _recording_write_atomic)

    async def _run():
        loop_thread_ids.append(threading.get_ident())
        await client._prepare_turn_controls(
            "ses_offloop",
            str(tmp_path),
            agent=None,
            model=None,
            reasoning_effort=None,
            system="You are helpful.",
        )
        expected_path = ready_dir / f"sys_{hashlib.sha256(b'ses_offloop').hexdigest()}.txt"
        assert expected_path.read_text(encoding="utf-8") == "You are helpful."
        await client._prepare_turn_controls(
            "ses_offloop",
            str(tmp_path),
            agent=None,
            model=None,
            reasoning_effort=None,
            system=None,
        )
        assert not expected_path.exists()

    asyncio.run(_run())
    assert len(write_thread_ids) == 1
    assert write_thread_ids[0] != loop_thread_ids[0]


def test_v2_wait_for_migration_rejects_failures_retries_transient_and_allows_404(monkeypatch):
    """Contract: wait_for_migration queries /api/experimental/migration/v1, allows 404, retries transient 5xx, and fails closed on errors/malformed responses.

    Regression: 503 returned a sanitized string payload, and `not isinstance(payload, dict)` treated it as ready instead of retrying/failing.
    Gap: Existing tests stubbed wait_for_migration directly and never exercised HTTP error/malformed status handling.
    """
    import modules.agents.opencode.v2_client as v2_mod

    monkeypatch.setattr(v2_mod, "_MIGRATION_POLL_SECONDS", 0.01)
    monkeypatch.setattr(v2_mod, "_MIGRATION_WAIT_TIMEOUT_SECONDS", 0.12)

    responses: list[tuple[int, str, str]] = []
    seen_paths: list[str] = []

    async def _handle_migration(request: web.Request) -> web.Response:
        seen_paths.append(request.path)
        status, content_type, body = responses.pop(0)
        return web.Response(status=status, content_type=content_type, text=body)

    async def _run():
        app = web.Application()
        app.router.add_get("/api/experimental/migration/v1", _handle_migration)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        client = OpenCodeV2ServerClient(f"http://127.0.0.1:{port}", auth_secret="test-secret")
        try:
            # 1) Transient 503 followed by running -> completed succeeds.
            responses[:] = [
                (503, "text/plain", "temporarily unavailable"),
                (200, "application/json", json.dumps({"status": "running"})),
                (200, "application/json", json.dumps({"status": "completed"})),
            ]
            await client.wait_for_migration()
            assert seen_paths == ["/api/experimental/migration/v1"] * 3

            # 2) Persistent 503 past deadline raises migration_unavailable (never silent success).
            responses[:] = [(503, "text/plain", "down")] * 50
            with pytest.raises(OpenCodeHistoryContinuityError) as exc_503:
                await client.wait_for_migration()
            assert exc_503.value.reason == "migration_unavailable"

            # 3) Non-transient 403 raises migration_unavailable immediately.
            responses[:] = [(403, "application/json", json.dumps({"error": "forbidden"}))]
            with pytest.raises(OpenCodeHistoryContinuityError) as exc_403:
                await client.wait_for_migration()
            assert exc_403.value.reason == "migration_unavailable"

            # 4) Malformed 200 HTML/non-dict raises migration_unavailable.
            responses[:] = [(200, "text/html", "<html>not json</html>")]
            with pytest.raises(OpenCodeHistoryContinuityError) as exc_html:
                await client.wait_for_migration()
            assert exc_html.value.reason == "migration_unavailable"

            # 5) Explicit 404 compatibility exception still returns normally.
            responses[:] = [(404, "application/json", json.dumps({"error": "not found"}))]
            await client.wait_for_migration()

            # 6) Explicit migration error fails loudly.
            responses[:] = [(200, "application/json", json.dumps({"status": "error", "error": "boom"}))]
            with pytest.raises(OpenCodeHistoryContinuityError) as exc_err:
                await client.wait_for_migration()
            assert exc_err.value.reason == "migration_failed"
        finally:
            await client.close_http_session()
            await runner.cleanup()

    asyncio.run(_run())


def test_opencode_native_auth_is_protocol_scoped_across_settings_options_and_readiness(
    tmp_path, monkeypatch
):
    """Contract: V2 Settings, Options, and Readiness use V2 connections/SQLite only and ignore stale V1 auth.json; V1 uses auth.json only.

    Regression: Legacy auth.json entries leaked into V2 Settings (masking live V2 OAuth and keeping providers configured after V2 disconnect), Options, and Readiness.
    Gap: Existing V2 auth tests had empty auth.json and did not exercise dual-store or post-disconnect V2 profiles.
    """
    import sqlite3
    import config.v2_compat as v2_compat
    import modules.agents.opencode.client_manager as oc_client_manager
    import vibe.api as api

    home = _setup_isolated_home(tmp_path, monkeypatch, "proto_auth_home")
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    auth_path = home / ".local" / "share" / "opencode" / "auth.json"
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    auth_path.write_text(
        json.dumps({"openai": {"type": "api", "key": "sk-legacy-v1-secret-9999"}}),
        encoding="utf-8",
    )

    db_path = home / ".local" / "share" / "opencode" / "opencode.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE credential (id TEXT, integration_id TEXT, connector_id TEXT, method_id TEXT, active INTEGER)"
        )
        conn.execute(
            "INSERT INTO credential VALUES ('cred_1', 'openai', 'openai', 'oauth', 1)"
        )
        conn.commit()
    finally:
        conn.close()

    def _make_lease(proto: str, v2_connections: dict):
        class _FakeServer:
            protocol = proto

            async def get_available_agents(self, _cwd):
                return []

            async def get_available_models(self, _cwd, **_kw):
                return {"providers": [{"id": "openai", "name": "OpenAI", "models": {"gpt-5": {}}}], "default": {}}

            get_native_available_models = get_available_models

            async def get_providers(self):
                if proto == PROTOCOL_V2:
                    return {
                        "all": [{"id": "openai", "name": "OpenAI", "integrationID": "openai"}],
                        "connected": list(v2_connections),
                        "connections": v2_connections,
                    }
                return {"all": [{"id": "openai", "name": "OpenAI"}], "connected": ["openai"]}

            async def get_provider_auth(self):
                return {"openai": [{"type": "oauth"}, {"type": "api"}]}

            async def get_default_config(self, _cwd):
                return {}

        class _Lease:
            server = _FakeServer()

            async def release(self):
                return None

        async def _acquire(*_a, **_k):
            return _Lease()

        return _acquire

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda _cfg: SimpleNamespace(
            opencode=SimpleNamespace(binary="opencode", port=4096, request_timeout_seconds=10)
        ),
    )

    # 1) Dual state on V2: live V2 OAuth wins over stale legacy auth.json api key.
    v2_oauth_lease = _make_lease(PROTOCOL_V2, {"openai": {"connected": True, "auth_type": "oauth"}})
    monkeypatch.setattr(api, "_opencode_lease", v2_oauth_lease)
    monkeypatch.setattr(oc_client_manager, "lease_opencode_server", v2_oauth_lease)

    settings_dual = asyncio.run(api._get_opencode_providers_async())
    openai_dual = next(p for p in settings_dual["providers"] if p["id"] == "openai")
    assert openai_dual["configured"] is True
    assert openai_dual["has_auth"] is True
    assert openai_dual["active_auth_type"] == "oauth"
    assert openai_dual["api_key_masked"] is None

    options_dual = asyncio.run(api.opencode_options_async("/tmp/workspace"))
    assert [p["id"] for p in options_dual["data"]["models"]["providers"]] == ["openai"]

    # 2) Post-disconnect on V2: native disconnect deletes the credential row;
    # empty V2 connections + empty V2 DB ignores stale auth.json.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM credential")
        conn.commit()
    finally:
        conn.close()

    api._OPENCODE_OPTIONS_CACHE.clear()
    v2_empty_lease = _make_lease(PROTOCOL_V2, {})
    monkeypatch.setattr(api, "_opencode_lease", v2_empty_lease)
    monkeypatch.setattr(oc_client_manager, "lease_opencode_server", v2_empty_lease)

    settings_disconnected = asyncio.run(api._get_opencode_providers_async())
    openai_disc = next(p for p in settings_disconnected["providers"] if p["id"] == "openai")
    assert openai_disc["configured"] is False
    assert openai_disc["has_auth"] is False
    assert openai_disc["active_auth_type"] is None
    assert openai_disc["api_key_masked"] is None

    options_disconnected = asyncio.run(api.opencode_options_async("/tmp/workspace"))
    assert options_disconnected["data"]["models"]["providers"] == []

    # Legacy auth.json is preserved untouched on disk.
    assert json.loads(auth_path.read_text(encoding="utf-8"))["openai"]["type"] == "api"

    # Readiness check on V2 (dual state -> subscription, disconnected -> none) vs V1 (auth.json -> api_key).
    from config.v2_config import AgentsConfig, OpenCodeConfig, RuntimeConfig, SlackConfig, V2Config
    from vibe import internal_client

    cfg = V2Config(
        mode="self_host",
        version="v2",
        slack=SlackConfig(),
        agents=AgentsConfig(opencode=OpenCodeConfig(enabled=True, cli_path="/fake/opencode")),
        runtime=RuntimeConfig(default_cwd="."),
    )
    cfg.model_hub.agents["opencode"].mode = "direct"
    detected_version = {"v": "2.0.32"}

    async def _fake_detect_cli_async(_cli_path, _name):
        return {"found": True, "status": "ok", "version": detected_version["v"]}

    async def _fake_backend_application(_name):
        return {"status_code": 200, "body": {"ok": True, "state": "applied"}}

    monkeypatch.setattr(api, "load_config", lambda: cfg)
    monkeypatch.setattr(api, "detect_cli_async", _fake_detect_cli_async)
    monkeypatch.setattr(internal_client, "backend_application", _fake_backend_application)
    monkeypatch.setattr("core.backend_restart.pending_native_backends", lambda *_a, **_k: set())
    monkeypatch.setattr(api, "opencode_permission_status", lambda **_kw: {"ok": True, "permission_allowed": True})

    # Re-enable V2 OAuth briefly to verify dual-state Readiness picks V2 subscription over stale V1 api_key.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO credential (id, integration_id, connector_id, method_id, active) "
            "VALUES ('cred_oauth_1', 'openai', 'chatgpt-oauth', 'chatgpt-oauth', 1)"
        )
        conn.commit()
    finally:
        conn.close()
    readiness_v2_dual = asyncio.run(api.get_backend_connection("opencode"))
    assert readiness_v2_dual["auth"] == "subscription"

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM credential")
        conn.commit()
    finally:
        conn.close()
    readiness_v2_disc = asyncio.run(api.get_backend_connection("opencode"))
    assert readiness_v2_disc["auth"] == "none"

    # 3) On V1 (1.19.6), the preserved auth.json still authenticates Settings, Options, and Readiness.
    api._OPENCODE_OPTIONS_CACHE.clear()
    v1_lease = _make_lease(PROTOCOL_V1, {})
    monkeypatch.setattr(api, "_opencode_lease", v1_lease)
    monkeypatch.setattr(oc_client_manager, "lease_opencode_server", v1_lease)
    detected_version["v"] = "1.19.6"

    settings_v1 = asyncio.run(api._get_opencode_providers_async())
    openai_v1 = next(p for p in settings_v1["providers"] if p["id"] == "openai")
    assert openai_v1["configured"] is True
    assert openai_v1["has_auth"] is True
    assert openai_v1["active_auth_type"] == "api"
    assert openai_v1["api_key_masked"] is not None

    options_v1 = asyncio.run(api.opencode_options_async("/tmp/workspace"))
    assert [p["id"] for p in options_v1["data"]["models"]["providers"]] == ["openai"]

    readiness_v1 = asyncio.run(api.get_backend_connection("opencode"))
    assert readiness_v1["auth"] == "api_key"


def test_v2_start_generation_writes_artifacts_off_event_loop(tmp_path, monkeypatch):
    """Contract: start_generation writes V2 auth/plugin artifacts and cleans them up off the controller asyncio loop.

    Regression: Synchronous write_generation_auth_secret / write_v2_generation_plugin (calling write_atomic + fsync)
    blocked the controller event loop during V2 generation startup.
    Gap: Existing startup tests did not assert thread identity for V2 artifact writes.
    """
    import threading

    import modules.agents.opencode.server as oc_server
    import modules.agents.opencode.v2_client as v2_mod
    from modules.agents.opencode.server import OpenCodeLaunchSpec

    records_dir = tmp_path / "generations"
    monkeypatch.setattr(oc_server, "generation_records_dir", lambda: records_dir)

    loop_thread_ids: list[int] = []
    artifact_thread_ids: list[tuple[str, int]] = []
    orig_write_secret = v2_mod.write_generation_auth_secret
    orig_write_plugin = v2_mod.write_v2_generation_plugin
    orig_remove_secret = v2_mod.remove_generation_auth_secret
    orig_remove_plugin = v2_mod.remove_v2_generation_plugin

    def _rec_write_secret(*args, **kwargs):
        artifact_thread_ids.append(("write_secret", threading.get_ident()))
        return orig_write_secret(*args, **kwargs)

    def _rec_write_plugin(*args, **kwargs):
        artifact_thread_ids.append(("write_plugin", threading.get_ident()))
        return orig_write_plugin(*args, **kwargs)

    def _rec_remove_secret(*args, **kwargs):
        artifact_thread_ids.append(("remove_secret", threading.get_ident()))
        return orig_remove_secret(*args, **kwargs)

    def _rec_remove_plugin(*args, **kwargs):
        artifact_thread_ids.append(("remove_plugin", threading.get_ident()))
        return orig_remove_plugin(*args, **kwargs)

    monkeypatch.setattr(v2_mod, "write_generation_auth_secret", _rec_write_secret)
    monkeypatch.setattr(v2_mod, "write_v2_generation_plugin", _rec_write_plugin)
    monkeypatch.setattr(v2_mod, "remove_generation_auth_secret", _rec_remove_secret)
    monkeypatch.setattr(v2_mod, "remove_v2_generation_plugin", _rec_remove_plugin)

    async def _fail_spawn(*_args, **_kwargs):
        raise FileNotFoundError("no binary")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail_spawn)

    spec = OpenCodeLaunchSpec(
        digest="d" * 64,
        binary="/nonexistent/opencode",
        binary_version="2.0.32",
        protocol=PROTOCOL_V2,
    )

    async def _run():
        loop_thread_ids.append(threading.get_ident())
        with pytest.raises(oc_server.OpenCodeGenerationStartError):
            await oc_server.start_generation(spec)

    asyncio.run(_run())
    names = [name for name, _tid in artifact_thread_ids]
    assert names == ["write_secret", "write_plugin", "remove_secret", "remove_plugin"]
    assert all(tid != loop_thread_ids[0] for _name, tid in artifact_thread_ids)

    # Also verify stop_generation offloads recursive V2 plugin/ready directory cleanup off the loop.
    artifact_thread_ids.clear()
    loop_thread_ids.clear()
    gen_id = "ocg_stopoffloop01"
    orig_write_secret(records_dir, gen_id, "stop-secret")
    plugin_dir, ready_dir = orig_write_plugin(records_dir, gen_id)
    (ready_dir / "sys_sample.txt").write_text("prompt", encoding="utf-8")
    gen = v2_mod.OpenCodeV2Generation(
        generation_id=gen_id,
        pid=999999,
        port=4096,
        spec_digest="d" * 64,
        process_created_at=None,
        process_start_token=None,
        binary="/nonexistent/opencode",
        binary_version="2.0.32",
        caller_context_path="",
        auth_secret="stop-secret",
        plugin_ready_dir=ready_dir,
    )
    gen.process_alive = lambda: False  # type: ignore[method-assign]

    async def _run_stop():
        loop_thread_ids.append(threading.get_ident())
        await oc_server.stop_generation(gen)

    asyncio.run(_run_stop())
    assert [name for name, _tid in artifact_thread_ids] == ["remove_secret", "remove_plugin"]
    assert all(tid != loop_thread_ids[0] for _name, tid in artifact_thread_ids)
    assert not plugin_dir.exists()
    assert not ready_dir.exists()


def test_opencode_migration_inventories_v2_static_provider_keys_and_headers(tmp_path, monkeypatch):
    """Contract: Model Hub migration inventories V2 providers.<id>.settings.apiKey as importable candidates,
    blocks V2 top-level headers explicitly, and cleans V2 settings.apiKey on takeover.

    Regression: _opencode_items only scanned V1 config["provider"], silently omitting V2 providers.*.settings.apiKey.
    Gap: Existing V2 migration tests only covered SQLite credential blockers and V1 provider.*.options.
    """
    from core.handlers.model_hub import migration as mh_migration
    from core.handlers.model_hub.migration_files import plan_native_cleanup
    from core.handlers.model_hub.migration_persisted import PersistedInventory

    home = _setup_isolated_home(
        tmp_path,
        monkeypatch,
        "v2_mig_home",
        {
            "providers": {
                "openai": {
                    "name": "OpenAI",
                    "package": "@ai-sdk/openai",
                    "settings": {
                        "apiKey": "sk-v2-static-fixture-1234",
                        "baseURL": "https://relay.example/v1",
                        "transport": "http",
                    },
                    "models": {
                        "gpt-5-v2": {
                            "modelID": "gpt-5-v2",
                            "name": "GPT-5 V2",
                            "variants": [{"id": "high"}],
                        }
                    },
                },
                "custom-hdr": {
                    "name": "Header Provider",
                    "package": "@ai-sdk/openai-compatible",
                    "settings": {"apiKey": "sk-v2-hdr-fixture-5678", "baseURL": "https://hdr.example/v1"},
                    "headers": {"X-Custom-Auth": "secret-hdr"},
                },
            }
        },
    )
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    persisted = PersistedInventory.read(home, ())
    items = mh_migration._opencode_items(
        home=home,
        mask_credential=lambda s: f"{s[:4]}...{s[-4:]}",
        project_roots=(),
        persisted=persisted,
    )

    importable = [i for i in items if i.proposed_action == "import" and i.vendor == "openai"]
    assert len(importable) == 1
    cand = importable[0]
    assert cand.secret == "sk-v2-static-fixture-1234"
    assert cand.base_url == "https://relay.example/v1"
    assert cand.protocol == "openai_responses"
    assert [m.id for m in cand.manual_models] == ["gpt-5-v2"]

    blocked_hdr = [
        i for i in items if i.proposed_action == "reauth" and i.notes_key == "settings.models.migration.blocked.headers"
    ]
    assert len(blocked_hdr) == 1

    # Plan cleanup for the imported V2 key: removes settings.apiKey and baseURL while preserving header provider.
    edits = {
        edit.path: edit
        for edit in plan_native_cleanup(
            [cand],
            home=home,
            project_roots=(),
            _include_shell=False,
            clean_api_keys=True,
        )
    }
    cfg_path = (home / ".config" / "opencode" / "opencode.json").absolute()
    assert cfg_path in edits
    after = json.loads(edits[cfg_path].after.decode("utf-8"))
    assert "apiKey" not in (after["providers"]["openai"].get("settings") or {})
    assert "baseURL" not in (after["providers"]["openai"].get("settings") or {})
    assert after["providers"]["custom-hdr"]["settings"]["apiKey"] == "sk-v2-hdr-fixture-5678"


def test_continuity_checkpoint_persistence_runs_off_loop_across_poll_and_stop(tmp_path):
    """Contract: Continuity checkpoint persistence from poll observation and stop capture runs awaited off the
    controller event loop (no SQLite lock stalls, preserved write ordering, both V1 and V2).

    Regression: Synchronous write_continuity_checkpoint inside _record_continuity_checkpoint stalled unrelated
    coroutines on the controller loop for the entire SQLite write-lock wait.
    Gap: Existing continuity tests used in-memory stubs that never contended on SQLite or checked loop thread identity.
    """
    import sqlite3
    import threading
    import time

    from modules.agents.opencode.agent import OpenCodeAgent
    from modules.agents.opencode.poll_loop import OpenCodePollLoop
    from storage.agent_session_rows import encode_session_value
    from storage.sessions_service import SQLiteSessionsService

    db_path = tmp_path / "contended.sqlite"
    svc = SQLiteSessionsService(db_path)
    with sqlite3.connect(db_path) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(agent_sessions)") if (r[3] and r[4] is None) or r[1] == "id"]
        vals = {
            "id": "ses_loop",
            "agent_backend": "opencode",
            "native_session_id": encode_session_value("oc_loop"),
            "metadata_json": "{}",
            "status": "active",
        }
        conn.execute(
            f"INSERT INTO agent_sessions({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
            [vals.get(k, "x") for k in cols],
        )

    agent = SimpleNamespace(sessions=svc, name="opencode")
    agent._record_continuity_checkpoint = OpenCodeAgent._record_continuity_checkpoint.__get__(agent)
    agent._capture_stopped_turn_continuity_evidence = OpenCodeAgent._capture_stopped_turn_continuity_evidence.__get__(agent)
    poll = OpenCodePollLoop(agent)

    async def _run():
        # Hold SQLite BEGIN IMMEDIATE on a background thread for 0.35s while observing continuity on the loop.
        held = threading.Event()
        release = threading.Event()

        def _hold_write_lock():
            with sqlite3.connect(db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                held.set()
                release.wait(2.0)

        holder = threading.Thread(target=_hold_write_lock)
        holder.start()
        await asyncio.to_thread(held.wait, 2.0)

        gaps: list[float] = []

        async def _heartbeat():
            while True:
                t0 = time.monotonic()
                await asyncio.sleep(0.01)
                gaps.append(time.monotonic() - t0)

        hb = asyncio.create_task(_heartbeat())
        try:
            async def _release_soon():
                await asyncio.sleep(0.25)
                release.set()

            releaser = asyncio.create_task(_release_soon())
            recorded = await poll._observe_native_continuity_evidence(
                agent_session_id="ses_loop",
                native_session_id="oc_loop",
                server=SimpleNamespace(protocol=PROTOCOL_V1),
                messages=[{"info": {"id": "msg_v1_first", "role": "assistant"}}],
                baseline_message_ids=set(),
                last_recorded_id=None,
            )
            await releaser
        finally:
            release.set()
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)
            await asyncio.to_thread(holder.join)

        assert recorded == "msg_v1_first"
        # Heartbeat must not stall for the 250ms SQLite lock wait.
        assert gaps and max(gaps) < 0.15
        cp1 = read_continuity_checkpoint(svc, "ses_loop", "oc_loop")
        assert cp1 is not None and cp1["last_completed_message_id"] == "msg_v1_first"

        # Stop path on V2 also awaits off-loop persistence in strict order, advancing over V1.
        class _StopV2Server:
            protocol = PROTOCOL_V2

            async def list_messages(self, _sid, _dir, **_kw):
                return [{"info": {"id": "msg_v2_stop", "role": "user"}}]

        await agent._capture_stopped_turn_continuity_evidence(
            agent_session_id="ses_loop",
            native_session_id="oc_loop",
            directory="/tmp",
            server=_StopV2Server(),
            baseline_message_ids={"msg_v1_first"},
        )
        cp2 = read_continuity_checkpoint(svc, "ses_loop", "oc_loop")
        assert cp2 is not None
        assert cp2["protocol"] == PROTOCOL_V2
        assert cp2["last_completed_message_id"] == "msg_v2_stop"
        assert cp2["turn_seq"] == 2

    asyncio.run(_run())


def test_v2_is_healthy_requires_valid_consistent_v2_version_and_offloads_pid_tree(monkeypatch):
    """Contract: OpenCodeV2Generation.is_healthy requires a valid 2.x version consistent with known binary_version
    and runs _pid_in_tree off the controller event loop.

    Regression: is_healthy accepted 'unknown', missing version with capabilities/pid, or mismatched 2.x versions,
    and called psutil-based _pid_in_tree inline on the controller loop.
    Gap: Existing health tests only checked V1 HTML rejection and valid 2.0.32 with matching pid.
    """
    import threading
    import modules.agents.opencode.v2_client as v2_mod

    pid_threads: list[int] = []
    loop_threads: list[int] = []
    monkeypatch.setattr(
        v2_mod,
        "_pid_in_tree",
        lambda _root, _pid: (pid_threads.append(threading.get_ident()) or True),
    )

    def _make_gen(payload: dict, *, binary_version: str | None = "2.0.32"):
        gen = v2_mod.OpenCodeV2Generation(
            generation_id="ocg_health_ver",
            pid=4242,
            port=4096,
            spec_digest="d" * 64,
            process_created_at=None,
            binary="/fake/opencode",
            binary_version=binary_version,
            caller_context_path="",
            auth_secret="sec",
        )
        gen._request_json = AsyncMock(return_value=(200, payload))  # type: ignore[method-assign]
        return gen

    async def _run():
        loop_threads.append(threading.get_ident())
        for bad in (
            {"version": "unknown", "capabilities": {"persistentPty": True}, "pid": 4242},
            {"version": None, "capabilities": {"persistentPty": True}, "pid": 4242},
            {"capabilities": {"persistentPty": True}, "pid": 4242},
            {"version": "1.19.6", "pid": 4242},
            {"version": "3.0.0", "pid": 4242},
            {"version": "2.0.30", "pid": 4242},
        ):
            g = _make_gen(bad)
            assert await g.is_healthy() is False

        g_ok = _make_gen({"version": "2.0.32", "pid": 4242, "capabilities": {}})
        assert await g_ok.is_healthy() is True
        g_v_prefix = _make_gen({"version": "v2.0.32", "pid": 4242})
        assert await g_v_prefix.is_healthy() is True

    asyncio.run(_run())
    assert len(pid_threads) == 2
    assert all(tid != loop_threads[0] for tid in pid_threads)


def test_v2_fork_point_uses_indexed_descending_queries_and_refuses_on_locked_db(tmp_path, monkeypatch):
    """Contract: V2 fork-point lookup uses indexed descending access without full-history payload parsing,
    and reserve_forked_session fails fast with SessionForkError(code='session_fork_native_busy') on native DB lock.

    Regression: _v2_running_fork_point scanned and parsed all historical rows and reserve_forked_session waited up to
    5s behind a foreign opencode.db lock while holding Avibe's BEGIN IMMEDIATE write lock.
    Gap: Existing fork tests used small unlocked databases and did not exercise native lock contention or query plan.
    """
    import sqlite3
    from core.services.session_fork import SessionForkError, reserve_forked_session
    from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider
    from tests.test_session_fork import _seed_source_session

    home = _setup_isolated_home(tmp_path, monkeypatch, "fork_lock_home")
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    native_db = OpenCodeNativeSessionProvider.default_db_path()
    native_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(native_db) as conn:
        conn.execute("CREATE TABLE session_v2(id TEXT PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE session_message (session_id TEXT, seq INT, id TEXT, type TEXT, data TEXT, PRIMARY KEY(session_id, seq))"
        )
        # First-turn session -> empty_history=True
        conn.execute(
            "INSERT INTO session_message VALUES ('oc-first', 0, 'msg_u0', 'user', '{\"text\":\"hi\"}')"
        )
        # Multi-turn session with trailing running assistant
        conn.executemany(
            "INSERT INTO session_message VALUES ('oc-multi', ?, ?, ?, ?)",
            [
                (0, "msg_0", "user", '{"text":"q0"}'),
                (1, "msg_1", "assistant", '{"time":{"completed":1}}'),
                (2, "msg_2", "user", '{"text":"q1"}'),
                (3, "msg_3", "assistant", '{"time":{}}'),
            ],
        )
        # Pin indexed descending access with no temp B-tree on the primary key.
        plan = " ".join(
            str(r[-1])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT seq, id, type, data FROM session_message "
                "WHERE session_id = ? AND type IN ('user', 'assistant') ORDER BY seq DESC LIMIT 1",
                ("oc-multi",),
            ).fetchall()
        )
        assert "SEARCH" in plan and "TEMP B-TREE" not in plan

    reader = OpenCodeNativeSessionProvider(str(native_db))
    first_pt = reader.running_fork_point_before_latest_user("oc-first", protocol="v2")
    assert first_pt.available is True and first_pt.empty_history is True and first_pt.message_id is None
    multi_pt = reader.running_fork_point_before_latest_user("oc-multi", protocol="v2")
    assert multi_pt.available is True and multi_pt.empty_history is False and multi_pt.message_id == "msg_2"

    app_db = tmp_path / "app.sqlite"
    sid = _seed_source_session(app_db, tmp_path, backend="opencode")
    with sqlite3.connect(app_db) as conn:
        conn.execute("UPDATE agent_sessions SET native_session_id='oc-multi' WHERE id=?", (sid,))

    # Under native EXCLUSIVE lock, reserve_forked_session fails fast with actionable retry instead of waiting/falling back.
    lock_conn = sqlite3.connect(native_db)
    try:
        lock_conn.execute("BEGIN EXCLUSIVE")
        with pytest.raises(SessionForkError) as exc_info:
            reserve_forked_session(
                source_session_id=sid,
                trim_latest_running_turn=True,
                native_turn_started=True,
                db_path=app_db,
            )
        assert exc_info.value.code == "session_fork_native_busy"
    finally:
        lock_conn.rollback()
        lock_conn.close()

    # Once unlocked, the exact same reservation succeeds with the precise cut point.
    res = reserve_forked_session(
        source_session_id=sid,
        trim_latest_running_turn=True,
        native_turn_started=True,
        db_path=app_db,
    )
    assert res.fork.opencode_fork_message_id == "msg_2"
    assert res.fork.opencode_fork_empty_history is False


def test_generation_record_persistence_offloads_serializes_and_prevents_stale_record_after_cancel_and_stop(
    tmp_path, monkeypatch
):
    """Contract: Generation record writes (mark_run_active/inactive, set_lease/drop_lease, stop_generation)
    run off the asyncio loop, serialize concurrent updates in order, roll back on error/cancellation, and
    never recreate a stale record after cleanup.

    Regression: Synchronous write_record/fsync stalled unrelated coroutines for ~330ms per update; unshielded
    cancellation could release the generation lock while a thread write was still in flight.
    Gap: Existing lifecycle tests did not exercise concurrent off-loop marker+lease writes or mid-fsync cancellation.
    """
    import threading
    import time

    import modules.agents.opencode.server as oc_server
    import modules.agents.opencode.v2_client as v2_mod

    records_dir = tmp_path / "generations"
    monkeypatch.setattr(oc_server, "generation_records_dir", lambda: records_dir)

    async def _run():
        # 1) Concurrent mark_run_active + set_lease under slow write_atomic keeps heartbeat responsive & ordered.
        for cls in (oc_server.OpenCodeGeneration, v2_mod.OpenCodeV2Generation):
            gen = cls(
                generation_id=f"ocg_ser_{cls.__name__}",
                pid=999998,
                port=4096,
                spec_digest="d" * 64,
                process_created_at=None,
                binary="/fake/opencode",
                binary_version="2.0.32" if cls is v2_mod.OpenCodeV2Generation else "1.19.6",
                caller_context_path="",
            )
            gen.process_alive = lambda: False  # type: ignore[method-assign]
            orig_write = oc_server.write_atomic
            write_threads: list[int] = []
            loop_tid = threading.get_ident()

            def _slow_write(path, content, **kwargs):
                write_threads.append(threading.get_ident())
                time.sleep(0.08)
                return orig_write(path, content, **kwargs)

            monkeypatch.setattr(oc_server, "write_atomic", _slow_write)
            gaps: list[float] = []

            async def _hb():
                while True:
                    t0 = time.monotonic()
                    await asyncio.sleep(0.01)
                    gaps.append(time.monotonic() - t0)

            hb = asyncio.create_task(_hb())
            try:
                await asyncio.gather(
                    gen.mark_run_active("ses_concurrent"),
                    gen.set_lease("lease_concurrent", time.time() + 60),
                )
            finally:
                hb.cancel()
                await asyncio.gather(hb, return_exceptions=True)
                monkeypatch.setattr(oc_server, "write_atomic", orig_write)

            assert len(write_threads) == 2 and all(t != loop_tid for t in write_threads)
            assert gaps and max(gaps) < 0.06
            persisted = json.loads(gen.record_path.read_text(encoding="utf-8"))
            assert persisted["active_run_sessions"] == ["ses_concurrent"]
            assert "lease_concurrent" in persisted["leases"]

            # 2) Cancelling set_lease mid-write waits for the in-flight worker before releasing the lock,
            #    rolls back in-memory lease, and concurrent stop_generation leaves NO stale record on disk.
            entered = threading.Event()
            release = threading.Event()

            def _gated_write(path, content, **kwargs):
                entered.set()
                release.wait(2.0)
                return orig_write(path, content, **kwargs)

            monkeypatch.setattr(oc_server, "write_atomic", _gated_write)
            lease_task = asyncio.create_task(gen.set_lease("lease_cancelled", time.time() + 60))
            await asyncio.to_thread(entered.wait, 2.0)
            stop_task = asyncio.create_task(oc_server.stop_generation(gen))
            await asyncio.sleep(0.02)
            lease_task.cancel()
            await asyncio.sleep(0.02)
            # Stop must still be waiting on the generation lock until the in-flight write finishes.
            assert not stop_task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await lease_task
            await stop_task
            monkeypatch.setattr(oc_server, "write_atomic", orig_write)

            assert "lease_cancelled" not in gen.leases
            assert not gen.record_path.exists()

        # 3) Cancelling OpenCodeRuntime.release_lease mid-drop_lease still releases the binding.
        gen_rel = v2_mod.OpenCodeV2Generation(
            generation_id="ocg_rel_cancel",
            pid=999997,
            port=4096,
            spec_digest="d" * 64,
            process_created_at=None,
            binary="/fake/opencode",
            binary_version="2.0.32",
            caller_context_path="",
        )
        await gen_rel.set_lease("l_cancel", time.time() + 60)
        entered_rel = threading.Event()
        release_rel = threading.Event()
        orig_write = oc_server.write_atomic

        def _slow_drop(path, content, **kwargs):
            entered_rel.set()
            release_rel.wait(2.0)
            return orig_write(path, content, **kwargs)

        binding_stub = SimpleNamespace(generation=SimpleNamespace(runtime=gen_rel), release=AsyncMock())
        mgr_stub = SimpleNamespace(_leases={"l_cancel": (binding_stub, None)})
        monkeypatch.setattr(oc_server, "write_atomic", _slow_drop)
        try:
            rel_task = asyncio.create_task(oc_client_manager.OpenCodeRuntime.release_lease(mgr_stub, "l_cancel"))
            await asyncio.to_thread(entered_rel.wait, 2.0)
            rel_task.cancel()
            release_rel.set()
            with pytest.raises(asyncio.CancelledError):
                await rel_task
        finally:
            monkeypatch.setattr(oc_server, "write_atomic", orig_write)
        assert not mgr_stub._leases
        assert binding_stub.release.await_count == 1

    asyncio.run(_run())
