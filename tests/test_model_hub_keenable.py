"""MH-SEARCH-SERVICES-001: Keenable keyed and opt-in keyless public REST search.

Protects the catalog-driven keyless HTTP path (headers, consent, admission,
rate-limit/refusal mapping, zero billing, direct egress, size/redirect bounds,
and persisted collision isolation) plus the keyed Keenable catalog row.
"""
from __future__ import annotations

import asyncio
import gzip
import json
from dataclasses import replace

import aiohttp
import pytest
from aiohttp import web

from config.v2_config import (
    ModelHubConfig,
    V2Config,
    hosted_tool_setting,
    model_hub_builtin_source,
)
from core.agent_core.messages import (
    HostedCost,
    HostedRecord,
    HostedResult,
    HostedSource,
    ProxyExecution,
    ServiceExecutorOrigin,
    ToolCallBlock,
)
from core.handlers.model_hub.adapter import SearchResponse
from core.handlers.model_hub.events import BoundedEventLog
from core.handlers.model_hub.hosted_tools import apply_hosted_tool_put
from core.handlers.model_hub.search_services import map_response, search_request
from core.handlers.model_hub.service import ModelHubService, V2ModelHubConfigStore
from core.hosted_activity import hosted_line, proxy_activity
from vibe import __version__
from vibe.model_hub_runtime import api_key_vendors
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter

KEENABLE_PUBLIC_SOURCE_ID = "src_keenablekeyless"
KEENABLE_PUBLIC_ENDPOINT = "https://api.keenable.ai/v1/search/public"


def _reroute_endpoint(monkeypatch, remote_url: str, local_url: str) -> None:
    orig_request = aiohttp.ClientSession.request

    def reroute(self, method, url, **kwargs):
        if str(url) == remote_url:
            url = local_url
        return orig_request(self, method, url, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "request", reroute)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["success", "rate_limited", "refused_400", "refused_422"])
async def test_keenable_public_opt_in_dispatch_headers_and_outcomes(tmp_path, monkeypatch, case):
    """MH-SEARCH-SERVICES-001: opt-in keyless Keenable sends X-Keenable-Title and maps outcomes."""
    calls = []

    async def peer(request):
        payload = await request.json()
        calls.append((request.method, request.path, dict(request.headers), payload))
        if case == "rate_limited":
            return web.json_response(
                {"error": "Rate limit exceeded", "code": "rate_limit_exceeded", "retryable": True},
                status=429,
                headers={"Retry-After": "42"},
            )
        if case == "refused_400":
            return web.json_response(
                {"error": "Missing required parameter", "message": '"query" is required', "code": "missing_parameter", "retryable": False},
                status=400,
            )
        if case == "refused_422":
            return web.json_response(
                {"error": "Unprocessable search query", "code": "invalid_query", "retryable": False},
                status=422,
            )
        return web.json_response({
            "query": payload["query"],
            "mode": "pro",
            "results": [
                {
                    "title": "Python asyncio TaskGroup",
                    "url": "https://docs.python.org/3/library/asyncio-task.html",
                    "description": "",
                    "snippet": "TaskGroup provides a structured concurrency primitive.",
                    "published_at": "2026-11-20T00:00:00Z",
                    "acquired_at": "2026-11-27T00:00:00Z",
                },
                {
                    "title": "Extra result",
                    "url": "https://example.org/extra",
                    "description": "",
                    "snippet": "Clamped by saved result limit.",
                },
            ],
        })

    app = web.Application()
    app.router.add_post("/v1/search/public", peer)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    local_url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1/search/public"
    _reroute_endpoint(monkeypatch, KEENABLE_PUBLIC_ENDPOINT, local_url)

    config = V2Config.default()
    config.model_hub.enabled = True
    config.save()
    store = V2ModelHubConfigStore()
    adapter = CLIProxyEngineAdapter()
    service = ModelHubService(store=store, adapter=adapter, events=BoundedEventLog(tmp_path / "events.json"))
    try:
        before = ModelHubConfig.from_payload(store.load().to_payload())
        # Off by default and outside the chain until opted in.
        assert [s.source_id for s in service.freeze_turn_hosted_tools(before).executors["web_search"]] == ["src_exakeyless"]
        assert not calls

        before.hosted_tools["web_search"] = apply_hosted_tool_put(before, "web_search", {
            "services": {KEENABLE_PUBLIC_SOURCE_ID: {"enabled": True, "results": 1}, "src_exakeyless": {"enabled": False}},
            "executor_order": [KEENABLE_PUBLIC_SOURCE_ID, "src_exakeyless"],
        })
        store.save(before)
        loaded = ModelHubConfig.from_payload(store.load().to_payload())
        assert hosted_tool_setting(loaded, "web_search").services[KEENABLE_PUBLIC_SOURCE_ID].enabled is True

        result = await asyncio.wait_for(
            service.run_hosted_tool(
                "web_search",
                {"arguments": {"query": "python asyncio TaskGroup"}},
                turn=service.freeze_turn_hosted_tools(loaded),
            ),
            timeout=3,
        )
        assert len(calls) == 1
        method, path, headers, payload = calls[0]
        assert method == "POST" and path == "/v1/search/public"
        assert headers.get("X-Keenable-Title") == "Avibe"
        assert headers.get("User-Agent") == f"Avibe/{__version__}"
        assert "Authorization" not in headers and "x-api-key" not in headers
        assert payload == {"query": "python asyncio TaskGroup", "max_results": 1, "snippet_max_length": 500}

        if case == "success":
            assert result["record"]["status"] == "completed"
            assert result["record"]["sources"] == [{
                "url": "https://docs.python.org/3/library/asyncio-task.html",
                "title": "Python asyncio TaskGroup",
                "snippet": "TaskGroup provides a structured concurrency primitive.",
                "page_age": "2026-11-20T00:00:00Z",
            }]
            assert result["execution"]["executor_origin"]["provider"] == "keenable-public"
            assert result["record"]["attempts"][0]["cost"] == {"basis": "list", "usd": 0}
        elif case == "rate_limited":
            assert result["record"]["status"] == "failed"
            assert result["record"]["error_code"] == "service_rate_limited"
            assert service._service_cooldowns.until(
                model_hub_builtin_source(KEENABLE_PUBLIC_SOURCE_ID), "keenable/public", service.now()
            ) is not None
        else:
            assert result["record"]["status"] == "failed"
            assert result["record"]["error_code"] == "service_refused"
            expected_detail = "Missing required parameter" if case == "refused_400" else "Unprocessable search query"
            assert expected_detail in result["record"]["error"]

        # Final admission refusal aborts before writing request bytes.
        async def refuse():
            raise RuntimeError("synthetic final admission refused")

        with pytest.raises(RuntimeError, match="synthetic final admission refused"):
            await adapter.search(
                KEENABLE_PUBLIC_SOURCE_ID, "keenable-public", "keenable/public", None, payload, on_sent=refuse,
            )
        assert len(calls) == 1

        # Explicit credentials are rejected for built-in anonymous services.
        rejected = await adapter.search(
            KEENABLE_PUBLIC_SOURCE_ID, "keenable-public", "keenable/public", "dummy-key-ref", payload,
        )
        assert rejected.error == "invalid_endpoint"
        assert len(calls) == 1
        assert not store.load().sources
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_freeze", [False, True])
async def test_keenable_public_persisted_collision_blocks_dispatch(tmp_path, monkeypatch, after_freeze):
    """MH-SEARCH-SERVICES-001: persisted collision on src_keenablekeyless cannot silently dispatch keyless."""
    config = V2Config.default()
    config.model_hub.enabled = True
    config.save()
    store = V2ModelHubConfigStore()
    loaded = ModelHubConfig.from_payload(store.load().to_payload())
    loaded.hosted_tools["web_search"] = apply_hosted_tool_put(loaded, "web_search", {
        "services": {KEENABLE_PUBLIC_SOURCE_ID: {"enabled": True}, "src_exakeyless": {"enabled": False}},
        "executor_order": [KEENABLE_PUBLIC_SOURCE_ID, "src_exakeyless"],
    })
    store.save(loaded)
    adapter = CLIProxyEngineAdapter()
    service = ModelHubService(store=store, adapter=adapter, events=BoundedEventLog(tmp_path / "events.json"))
    calls = []

    async def spy(*args, **kwargs):
        calls.append(args)
        raise AssertionError("persisted collision reached service dispatch")

    monkeypatch.setattr(adapter, "search", spy)
    turn = service.freeze_turn_hosted_tools(store.load()) if after_freeze else None
    loaded.sources.append(replace(model_hub_builtin_source(KEENABLE_PUBLIC_SOURCE_ID), credential_ref="dummy-explicit-ref"))
    store.save(loaded)
    result = await service.run_hosted_tool(
        "web_search",
        {"arguments": {"query": "synthetic collision"}},
        turn=turn or service.freeze_turn_hosted_tools(store.load()),
    )
    assert result["record"]["status"] == "failed"
    assert not calls


@pytest.mark.asyncio
async def test_keenable_public_ignores_environment_https_proxy(monkeypatch):
    """MH-SEARCH-SERVICES-001: keyless HTTP search uses direct TLS egress, ignoring HTTPS_PROXY."""
    proxy_lines, direct_handshakes = [], []

    async def proxy(reader, writer):
        try:
            data = await reader.readuntil(b"\r\n\r\n")
            proxy_lines.append(data.split(b"\r\n", 1)[0])
            writer.write(b"HTTP/1.1 502 Synthetic Proxy\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def direct(reader, writer):
        try:
            data = await reader.read(5)
            direct_handshakes.append(bool(data and data[0] == 22))
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(proxy, "127.0.0.1", 0) as proxy_server, \
            await asyncio.start_server(direct, "127.0.0.1", 0) as target:
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy_server.sockets[0].getsockname()[1]}")
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(name, "")
        original = api_key_vendors.api_key_vendor_entry
        vendor = original("keenable-public")
        target_url = f"https://127.0.0.1:{target.sockets[0].getsockname()[1]}/v1/search/public"
        monkeypatch.setattr(
            api_key_vendors,
            "api_key_vendor_entry",
            lambda key: replace(vendor, search={**vendor.search, "endpoint": target_url})
            if key == "keenable-public" else original(key),
        )
        adapter = CLIProxyEngineAdapter()
        result = await asyncio.wait_for(
            adapter.search(KEENABLE_PUBLIC_SOURCE_ID, "keenable-public", "keenable/public", None, {"query": "test"}),
            timeout=3,
        )
        assert result.error == "connection" and result.on_sent_fired is False
        assert direct_handshakes == [True]
        assert proxy_lines == []


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["redirect", "oversize"])
async def test_keenable_public_rejects_redirects_and_oversized_responses(monkeypatch, boundary):
    """MH-SEARCH-SERVICES-001: keyless HTTP search refuses redirects and bounds decoded bodies to 8 MiB."""
    received = []

    async def peer(request):
        received.append(request.path)
        if boundary == "redirect":
            return web.Response(status=307, headers={"Location": "/other"})
        wire = gzip.compress(b" " * (8 * 1024 * 1024 + 16) + b'{"results":[]}')
        return web.Response(body=wire, content_type="application/json", headers={"Content-Encoding": "gzip"})

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", peer)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        local_url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1/search/public"
        _reroute_endpoint(monkeypatch, KEENABLE_PUBLIC_ENDPOINT, local_url)
        adapter = CLIProxyEngineAdapter()
        answer = await asyncio.wait_for(
            adapter.search(
                KEENABLE_PUBLIC_SOURCE_ID,
                "keenable-public",
                "keenable/public",
                None,
                {"query": "test", "max_results": 2, "snippet_max_length": 500},
            ),
            timeout=5,
        )
    finally:
        await runner.cleanup()

    assert received == ["/v1/search/public"]
    if boundary == "redirect":
        assert answer.http_status == 307 and answer.error == "redirect"
    else:
        assert answer.error == "body_too_large" and answer.body is None


def test_keenable_keyed_catalog_request_response_outcomes_and_billing():
    """Keyed Keenable row follows #4463: x-api-key, snippet_max_length=500, $4/1k, and exact status mapping."""
    entry = api_key_vendors.api_key_vendor_entry("keenable")
    assert entry is not None and not entry.built_in and entry.protocol == "search"
    service = api_key_vendors.search_service("keenable", "search")
    assert service is not None
    assert service["service_id"] == "keenable/search"
    assert service["endpoint"] == "https://api.keenable.ai/v1/search"
    assert service["auth"] == "x-api-key"
    assert service["free_check"] is None
    assert service["privacy"] == {"provider": "Keenable", "url": "https://docs.keenable.ai/data-privacy"}
    assert search_request(service, "agent search", 5) == {
        "query": "agent search",
        "max_results": 5,
        "snippet_max_length": 500,
    }

    ok_body = json.dumps({
        "results": [{
            "url": "https://docs.keenable.ai/api-reference/search",
            "title": "Search API",
            "description": "",
            "snippet": "Relevant snippet text.",
            "published_at": "2026-11-28T00:00:00Z",
        }],
    }).encode("utf-8")
    ok = map_response(service, SearchResponse(200, {}, ok_body), sent=True, results=5, say=lambda key: key)
    assert ok.record == {
        "status": "completed",
        "sources": [{
            "url": "https://docs.keenable.ai/api-reference/search",
            "title": "Search API",
            "snippet": "Relevant snippet text.",
            "page_age": "2026-11-28T00:00:00Z",
        }],
    }
    assert ok.billable is True and ok.uncertain is False
    assert ok.cost == HostedCost(basis="list", usd=0.004)

    for status, expected_code, expected_blocker, expected_cooling in (
        (401, "service_key_invalid", "models.source.needs_action.credential_revoked", False),
        (402, "service_balance", "models.source.needs_action.balance_exhausted", False),
        (400, "service_refused", None, False),
        (422, "service_refused", None, False),
        (429, "service_unavailable", None, True),
    ):
        err_body = json.dumps({"error": f"status {status}"}).encode("utf-8")
        res = map_response(service, SearchResponse(status, {}, err_body), sent=True, results=5, say=lambda key: key)
        assert res.record["error_code"] == expected_code
        assert res.blocker == expected_blocker
        assert res.cooling is expected_cooling
        assert res.billable is False


def test_hosted_activity_renders_keenable_free_and_catalog_builtin():
    """Hosted activity IM projection localizes Keenable (free) and marks zero cost as free."""
    call = ToolCallBlock(id="call_keenable", name="web_search", arguments={"query": "asyncio"})
    result = HostedResult(
        record=HostedRecord(
            status="completed",
            sources=(HostedSource(url="https://docs.python.org/3/library/asyncio.html", title="asyncio"),),
        ),
        execution=ProxyExecution(
            executor_origin=ServiceExecutorOrigin(
                provider="keenable-public",
                api="search_api",
                model="keenable/public",
            ),
            executor_source_id=KEENABLE_PUBLIC_SOURCE_ID,
            executor_billing="metered",
            cost=HostedCost(basis="list", usd=0),
        ),
    )
    activity = proxy_activity(call, result, source_names=lambda _sid: "Keenable (free)")
    en_line = hosted_line(activity, "en")
    zh_line = hosted_line(activity, "zh")
    assert "Keenable (free)" in en_line and "Free" in en_line
    assert "Keenable（免费）" in zh_line and "免费" in zh_line
