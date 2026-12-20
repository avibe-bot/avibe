"""MH-SEARCH-SERVICES-001: keyed You.com search and opt-in keyless You.com MCP search.

Synthetic HTTP peers cover the catalog rows, request mapping, auth header,
outcome mapping, consent (off until the user opts in), and the keyless MCP
transport (JSON and SSE replies, notifications before the result).
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import aiohttp
import pytest
from aiohttp import web
from jsonschema import Draft7Validator
from pathlib import Path

from config.v2_config import (
    ModelHubConfig,
    V2Config,
    hosted_tool_setting,
    is_builtin_search_source_id,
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
from vibe.model_hub_runtime.state import EngineStateStore

YOUCOM_SOURCE_ID = "src_youcomkeyless"
YOUCOM_MCP_ENDPOINT = "https://api.you.com/mcp/free"
YOUCOM_KEYED_ENDPOINT = "https://ydc-index.io/v1/search"

WEB_RESULT = {
    "url": "https://docs.python.org/3/library/asyncio-task.html",
    "title": "Coroutines and tasks",
    "description": "Short description that is not used when snippets exist.",
    "snippets": ["First excerpt.", "Second excerpt."],
    "page_age": "2026-10-18T10:15:13",
    "thumbnail_url": "https://example.test/thumb.png",
}
EXTRA_RESULT = {"url": "https://example.org/extra", "title": "Extra", "snippets": ["Clamped by the saved result limit."]}


def _say(key: str) -> str:
    return key


def _body(*rows, news=()):
    return {"results": {"web": list(rows), "news": list(news)}, "metadata": {"query": "q"}}


def test_youcom_catalog_rows_are_valid_and_opt_in():
    """Both rows validate against the shipped schema; the free row is off by default and outside the chain."""
    catalog = json.loads(Path("vibe/data/api_key_vendors.json").read_text(encoding="utf-8"))
    schema = json.loads(Path("vibe/data/api_key_vendors.schema.json").read_text(encoding="utf-8"))
    Draft7Validator(schema).validate(catalog)

    keyed = api_key_vendors.api_key_vendor_entry("youcom")
    free = api_key_vendors.api_key_vendor_entry("youcom-mcp")
    assert keyed is not None and not keyed.built_in and keyed.protocol == "search"
    assert free is not None and free.built_in and free.source_id == YOUCOM_SOURCE_ID
    assert is_builtin_search_source_id(YOUCOM_SOURCE_ID)
    assert not is_builtin_search_source_id("src_youcom")

    service = api_key_vendors.search_service("youcom", "search")
    assert service["service_id"] == "youcom/search"
    assert service["endpoint"] == YOUCOM_KEYED_ENDPOINT
    assert service["auth"] == "x-api-key"
    assert service["request"]["method"] == "POST"
    assert service["price"]["usd_per_1k"] == 5.0 and service["price"]["extra"] == []

    free_service = api_key_vendors.search_service("youcom-mcp", "search")
    assert free_service["service_id"] == "youcom/mcp"
    assert free_service["endpoint"] == YOUCOM_MCP_ENDPOINT
    assert free_service["auth"] == "none"
    assert free_service["mcp"] == {"tool": "you-search", "required_arguments": ["query"], "headers": {}}
    assert free_service["default_enabled"] is False and free_service["default_in_chain"] is False
    assert free_service["price"]["usd_per_1k"] == 0


def test_youcom_request_mapping_for_both_rows():
    keyed = api_key_vendors.search_service("youcom", "search")
    free = api_key_vendors.search_service("youcom-mcp", "search")
    assert search_request(keyed, "python asyncio", 5) == {"query": "python asyncio", "count": 5}
    assert search_request(free, "python asyncio", 5) == {"query": "python asyncio", "count": 5}


@pytest.mark.parametrize("vendor", ["youcom", "youcom-mcp"])
def test_youcom_maps_web_results_and_clamps_to_saved_limit(vendor):
    service = api_key_vendors.search_service(vendor, "search")
    payload = _body(WEB_RESULT, EXTRA_RESULT)
    if vendor == "youcom-mcp":
        payload = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
    response = SearchResponse(200, {}, json.dumps(payload).encode("utf-8"))
    mapped = map_response(service, response, sent=True, results=1, say=_say)
    assert mapped.record == {
        "status": "completed",
        "sources": [{
            "url": WEB_RESULT["url"],
            "title": "Coroutines and tasks",
            "snippet": "First excerpt." + ("\n\n" if vendor == "youcom-mcp" else "\n") + "Second excerpt.",
            "page_age": "2026-10-18T10:15:13",
        }],
    }
    if vendor == "youcom":
        assert mapped.billable is True and mapped.cost == HostedCost(basis="list", usd=0.005)
    else:
        assert mapped.billable is False and mapped.cost == HostedCost(basis="list", usd=0)


@pytest.mark.parametrize("vendor", ["youcom", "youcom-mcp"])
def test_youcom_rejects_non_http_urls_and_unreadable_bodies(vendor):
    service = api_key_vendors.search_service(vendor, "search")
    payload = _body({"url": "javascript:alert(1)", "title": "bad", "snippets": ["x"]})
    if vendor == "youcom-mcp":
        payload = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": payload}}
    unreadable = map_response(service, SearchResponse(200, {}, json.dumps(payload).encode()), sent=True, results=3, say=_say)
    assert unreadable.record["error_code"] == "service_unreadable"
    garbage = map_response(service, SearchResponse(200, {}, b"not json"), sent=True, results=3, say=_say)
    assert garbage.record["error_code"] == "service_unreadable"
    empty = _body()
    if vendor == "youcom-mcp":
        empty = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": empty}}
    none = map_response(service, SearchResponse(200, {}, json.dumps(empty).encode()), sent=True, results=3, say=_say)
    assert none.record == {"status": "completed", "sources": []}


def test_youcom_keyed_outcomes_and_billing():
    service = api_key_vendors.search_service("youcom", "search")
    for status, code, blocker, cooling in (
        (401, "service_key_invalid", "models.source.needs_action.credential_revoked", False),
        (403, "service_key_invalid", "models.source.needs_action.credential_revoked", False),
        (402, "service_balance", "models.source.needs_action.balance_exhausted", False),
        (400, "service_refused", None, False),
        (422, "service_refused", None, False),
        (429, "service_unavailable", None, True),
        (503, "service_unavailable", None, True),
    ):
        body = json.dumps({"message": f"status {status}"}).encode()
        mapped = map_response(service, SearchResponse(status, {}, body), sent=True, results=5, say=_say)
        assert mapped.record["error_code"] == code, status
        assert mapped.blocker == blocker, status
        assert mapped.cooling is cooling, status
        assert mapped.billable is False, status


def test_youcom_free_outcomes_never_bill_or_block_the_source():
    service = api_key_vendors.search_service("youcom-mcp", "search")
    limited = map_response(service, SearchResponse(429, {}, b'{"error":"too many requests"}'), sent=True, results=5, say=_say)
    assert limited.record["error_code"] == "service_rate_limited" and limited.cooling is True
    tool_error = {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": [{"type": "text", "text": "Error: Rate limited by You.com API. Please try again later."}]}}
    errored = map_response(service, SearchResponse(200, {}, json.dumps(tool_error).encode()), sent=True, results=5, say=_say)
    assert errored.record["error_code"] == "service_rate_limited"
    rpc = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "boom"}}
    broken = map_response(service, SearchResponse(200, {}, json.dumps(rpc).encode()), sent=True, results=5, say=_say)
    assert broken.record["error_code"] == "service_unavailable"
    for result in (limited, errored, broken):
        assert result.billable is False and result.uncertain is False and result.blocker is None


@pytest.mark.asyncio
async def test_youcom_keyed_adapter_posts_json_with_x_api_key(tmp_path, monkeypatch):
    """The keyed row sends POST {query, count} with X-API-Key, never Authorization."""
    calls = []

    async def peer(request):
        calls.append((request.method, request.path, dict(request.headers), await request.json()))
        return web.json_response(_body(WEB_RESULT))

    app = web.Application()
    app.router.add_post("/v1/search", peer)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    local_url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1/search"
    original = aiohttp.ClientSession.request

    def reroute(self, method, url, **kwargs):
        return original(self, method, local_url if str(url) == YOUCOM_KEYED_ENDPOINT else url, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "request", reroute)
    store = EngineStateStore(tmp_path / "state")
    store.prepare_instance("youcom-keyed")
    secret = "test-secret-value"
    ref = store.store_api_key(secret, vendor="youcom", protocol="search", base_url=None)
    adapter = CLIProxyEngineAdapter(state_store=store)
    try:
        response = await adapter.search(
            "src_youcomkeyed", "youcom", "youcom/search", ref, {"query": "asyncio", "count": 2},
        )
        assert response.http_status == 200 and not response.error
        assert len(calls) == 1
        method, path, headers, payload = calls[0]
        assert (method, path) == ("POST", "/v1/search")
        assert headers.get("x-api-key") == secret and "Authorization" not in headers
        assert payload == {"query": "asyncio", "count": 2}
        mapped = map_response(
            api_key_vendors.search_service("youcom", "search"), response, sent=True, results=2, say=_say,
        )
        assert mapped.record["status"] == "completed" and mapped.record["sources"][0]["url"] == WEB_RESULT["url"]

        # A keyed call needs its credential; a mismatched endpoint path is refused before any request.
        missing = await adapter.search("src_youcomkeyed", "youcom", "youcom/search", None, {"query": "x"})
        assert missing.error == "invalid_endpoint"
        wrong_service = await adapter.search("src_youcomkeyed", "youcom", "other/search", ref, {"query": "x"})
        assert wrong_service.error == "invalid_endpoint"
        assert len(calls) == 1
    finally:
        await runner.cleanup()


def _mcp_peer(calls, *, mode: str):
    """A stateless You.com-style MCP peer: JSON or SSE replies, with a notification before the result."""

    async def peer(request):
        payload = await request.json() if request.method == "POST" else {}
        calls.append((request.method, payload.get("method"), dict(request.headers), payload))
        if request.method != "POST":
            return web.Response(status=405)
        method = payload["method"]
        if method == "notifications/initialized":
            return web.Response(status=202)
        if method == "initialize":
            result = {"protocolVersion": payload["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "synthetic", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "you-search", "inputSchema": {"type": "object", "properties": {
                "query": {"type": "string"}, "count": {"type": "integer"}}, "required": ["query"]}}]}
        else:
            assert method == "tools/call" and payload["params"]["name"] == "you-search"
            if mode == "limited":
                return web.json_response({"error": "Too many requests"}, status=429)
            if mode == "tool_error":
                result = {"isError": True, "content": [{"type": "text", "text": "Rate limit exceeded"}]}
            else:
                result = {"content": [{"type": "text", "text": json.dumps(_body(WEB_RESULT, EXTRA_RESULT))}]}
        reply = {"jsonrpc": "2.0", "id": payload["id"], "result": result}
        if method == "tools/call" and mode == "sse":
            notice = {"jsonrpc": "2.0", "method": "notifications/message",
                      "params": {"level": "info", "data": "Search successful"}}
            body = "".join(f"event: message\ndata: {json.dumps(m)}\n\n" for m in (notice, reply))
            return web.Response(body=body.encode(), content_type="text/event-stream")
        return web.json_response(reply)

    return peer


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["json", "sse", "tool_error", "limited"])
async def test_youcom_free_is_opt_in_and_dispatches_through_the_shared_mcp_client(tmp_path, monkeypatch, mode):
    calls = []
    app = web.Application()
    app.router.add_route("*", "/mcp/free", _mcp_peer(calls, mode=mode))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    local = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/mcp/free"
    original = api_key_vendors.api_key_vendor_entry
    vendor = original("youcom-mcp")
    monkeypatch.setattr(
        api_key_vendors, "api_key_vendor_entry",
        lambda key: replace(vendor, search={**vendor.search, "endpoint": local}) if key == "youcom-mcp" else original(key),
    )
    config = V2Config.default()
    config.model_hub.enabled = True
    config.save()
    store = V2ModelHubConfigStore()
    adapter = CLIProxyEngineAdapter()
    service = ModelHubService(store=store, adapter=adapter, events=BoundedEventLog(tmp_path / "events.json"))
    try:
        before = ModelHubConfig.from_payload(store.load().to_payload())
        # Nothing changes until the user enables it: Exa stays the only executor and no request is sent.
        assert [s.source_id for s in service.freeze_turn_hosted_tools(before).executors["web_search"]] == ["src_exakeyless"]
        assert not calls

        before.hosted_tools["web_search"] = apply_hosted_tool_put(before, "web_search", {
            "services": {YOUCOM_SOURCE_ID: {"enabled": True, "results": 1}, "src_exakeyless": {"enabled": False}},
            "executor_order": [YOUCOM_SOURCE_ID, "src_exakeyless"],
        })
        store.save(before)
        loaded = ModelHubConfig.from_payload(store.load().to_payload())
        assert hosted_tool_setting(loaded, "web_search").services[YOUCOM_SOURCE_ID].enabled is True

        result = await asyncio.wait_for(
            service.run_hosted_tool(
                "web_search", {"arguments": {"query": "python asyncio TaskGroup"}},
                turn=service.freeze_turn_hosted_tools(loaded),
            ),
            timeout=5,
        )
        tool_calls = [c for c in calls if c[1] == "tools/call"]
        assert len(tool_calls) == 1
        assert tool_calls[0][3]["params"]["arguments"] == {"query": "python asyncio TaskGroup", "count": 1}
        assert all(h.get("User-Agent") == f"Avibe/{__version__}" for _, _, h, _ in calls)
        assert all("Authorization" not in h and "x-api-key" not in h and "X-API-Key" not in h for _, _, h, _ in calls)
        assert all("application/json" in h.get("Accept", "") and "text/event-stream" in h.get("Accept", "") for _, _, h, _ in calls)

        if mode in {"json", "sse"}:
            assert result["record"]["status"] == "completed"
            assert result["record"]["sources"] == [{
                "url": WEB_RESULT["url"], "title": "Coroutines and tasks",
                "snippet": "First excerpt.\n\nSecond excerpt.", "page_age": "2026-10-18T10:15:13",
            }]
            assert result["execution"]["executor_origin"]["provider"] == "youcom-mcp"
            assert result["record"]["attempts"][0]["cost"] == {"basis": "list", "usd": 0}
        else:
            assert result["record"]["status"] == "failed"
            assert result["record"]["error_code"] == "service_rate_limited"

        # An explicit credential never reaches the anonymous identity.
        count = len(calls)
        rejected = await adapter.search(YOUCOM_SOURCE_ID, "youcom-mcp", "youcom/mcp", "dummy-key-ref", {"query": "x"})
        assert rejected.error == "invalid_endpoint" and len(calls) == count
        assert not store.load().sources
    finally:
        for client in adapter._keyless_clients.values():
            await client.close()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_freeze", [False, True])
async def test_youcom_free_persisted_collision_blocks_dispatch(tmp_path, monkeypatch, after_freeze):
    """A persisted Source that reuses the anonymous id cannot silently dispatch keyless."""
    config = V2Config.default()
    config.model_hub.enabled = True
    config.save()
    store = V2ModelHubConfigStore()
    loaded = ModelHubConfig.from_payload(store.load().to_payload())
    loaded.hosted_tools["web_search"] = apply_hosted_tool_put(loaded, "web_search", {
        "services": {YOUCOM_SOURCE_ID: {"enabled": True}, "src_exakeyless": {"enabled": False}},
        "executor_order": [YOUCOM_SOURCE_ID, "src_exakeyless"],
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
    loaded.sources.append(replace(model_hub_builtin_source(YOUCOM_SOURCE_ID), credential_ref="dummy-explicit-ref"))
    store.save(loaded)
    result = await service.run_hosted_tool(
        "web_search", {"arguments": {"query": "synthetic collision"}},
        turn=turn or service.freeze_turn_hosted_tools(store.load()),
    )
    assert result["record"]["status"] == "failed"
    assert not calls


def test_hosted_activity_renders_youcom_free_label_in_both_languages():
    call = ToolCallBlock(id="call_youcom", name="web_search", arguments={"query": "asyncio"})
    result = HostedResult(
        record=HostedRecord(
            status="completed",
            sources=(HostedSource(url="https://docs.python.org/3/library/asyncio.html", title="asyncio"),),
        ),
        execution=ProxyExecution(
            executor_origin=ServiceExecutorOrigin(provider="youcom-mcp", api="search_api", model="youcom/mcp"),
            executor_source_id=YOUCOM_SOURCE_ID,
            executor_billing="metered",
            cost=HostedCost(basis="list", usd=0),
        ),
    )
    activity = proxy_activity(call, result, source_names=lambda _sid: "You.com (free)")
    en_line = hosted_line(activity, "en")
    zh_line = hosted_line(activity, "zh")
    assert "You.com (free)" in en_line and "Free" in en_line
    assert "You.com（免费）" in zh_line and "免费" in zh_line
