"""Focused contract tests for OpenCode 2.x native HTTP transport, lifecycle, continuity, and auth."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
from aiohttp import web
import pytest

from core.handlers.model_hub import migration as mh_migration
from core.services.session_fork import reserve_forked_session
from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider
from modules.agents.opencode import client_manager as oc_client_manager
from modules.agents.opencode import picker_inventory
from modules.agents.opencode import server as oc_server
from modules.agents.opencode.agent import OpenCodeAgent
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

        runner, base_url, _port = await _start_test_http_server([
            ("GET", "/api/session/ses_1/message", messages_handler),
        ])
        try:
            client = OpenCodeV2ServerClient(base_url, auth_secret=secret)
            try:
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
            finally:
                await client.close_http_session()
        finally:
            await runner.cleanup()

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

        runner, base_url, _port = await _start_test_http_server([
            ("POST", "/api/session/ses_1/agent", handle_any),
            ("POST", "/api/session/ses_1/model", handle_any),
            ("POST", "/api/session/ses_1/prompt", handle_any),
            ("GET", "/api/session/ses_1/inbox", handle_any),
            ("GET", "/api/session/active", handle_any),
        ])
        try:
            client = OpenCodeV2ServerClient(base_url, auth_secret=secret, plugin_ready_dir=ready_dir)
            try:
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
            finally:
                await client.close_http_session()
        finally:
            await runner.cleanup()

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

        runner, base_url, _port = await _start_test_http_server([
            ("GET", "/api/integration", integrations),
            ("POST", "/api/integration/openai/connect/oauth", start_oauth),
            ("GET", "/api/integration/openai/connect/oauth/att_123", poll_oauth),
            ("DELETE", "/api/integration/openai/connect/oauth/{aid}", cancel_oauth),
            ("GET", "/api/credential", list_creds),
            ("DELETE", "/api/credential/{cid}", del_cred),
        ])
        try:
            client = OpenCodeV2ServerClient(base_url, auth_secret=secret)
            try:
                started = await client.start_provider_oauth("openai", method=0)
                assert started["attemptID"] == "att_123"
                assert await client.wait_provider_oauth("openai", attempt_id="att_123", timeout=5.0) == {}
                await client.cancel_provider_oauth("openai", "att_123")
                assert cancelled_attempts == ["att_123"]

                await client.remove_provider_auth("openai")
                assert deleted_creds == ["cred_oai"]
            finally:
                await client.close_http_session()
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_continuity_guard_prevents_v2_to_v1_downgrade_and_stale_v1_overwrite():
    """Contract: V2 checkpoint rejects V1 downgrade when V2 message is absent, and late V1 completion cannot overwrite V2 checkpoint.
    Regression: Downgrading OpenCode silently loses V2 turns or late V1 writer corrupts continuity state.
    Gap: Master had no cross-version continuity checkpoint.
    """
    store: dict[tuple, dict] = {}
    sessions = SimpleNamespace(
        get_agent_session_runtime_marker=lambda sid, *, backend, native_session_id, key: store.get(
            (sid, backend, native_session_id, key)
        ),
        set_agent_session_runtime_marker=lambda sid, *, backend, native_session_id, key, value: store.__setitem__(
            (sid, backend, native_session_id, key), value
        ),
    )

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
