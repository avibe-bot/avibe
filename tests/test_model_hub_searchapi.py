"""MH-SEARCH-SERVICES-001: keyed SearchApi search, absent until the user adds a key.

A synthetic HTTP peer covers the catalog row, the GET request, the key check,
result mapping, and the outcomes SearchApi reports inside a 200 body.
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from jsonschema import Draft7Validator

from config.v2_config import ModelHubConfig, V2Config
from core.agent_core.messages import HostedCost
from core.handlers.model_hub.adapter import SearchResponse
from core.handlers.model_hub.events import BoundedEventLog
from core.handlers.model_hub.search_services import map_response, search_request
from core.handlers.model_hub.service import ModelHubError, ModelHubService, V2ModelHubConfigStore
from vibe.model_hub_runtime import api_key_vendors
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.state import EngineStateStore

ORIGIN = "https://www.searchapi.io"
KEY = "test-secret-value"
GOTO = "https://www.google.com/goto?url=CAESabc123"
NO_RESULTS = "Google didn't return any results."
PROVIDER_TEXT = "provider detail that must stay private"

ROW = {
    "position": 1,
    "title": "Coroutines and tasks",
    "link": "https://docs.python.org/3/library/asyncio-task.html",
    "domain": "docs.python.org",
    "snippet": "This section outlines high-level asyncio APIs.",
    "date": "Oct 23, 2026",
}


def _say(key: str) -> str:
    return key


def _service():
    return api_key_vendors.search_service("searchapi", "search")


def _body(*rows, status="Success", **fields):
    return {"search_metadata": {"id": "search_1", "status": status}, "organic_results": list(rows), **fields}


def _map(body, *, status=200, results=5):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return map_response(_service(), SearchResponse(status, {}, raw), sent=True, results=results, say=_say)


@asynccontextmanager
async def _peer(monkeypatch, handler):
    """Serve the SearchApi origin from a loopback peer; any other host stays unreachable for these tests."""
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    local = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    original = aiohttp.ClientSession.request

    def reroute(self, method, url, **kwargs):
        assert str(url).startswith(f"{ORIGIN}/api/v1/")
        return original(self, method, local + str(url)[len(ORIGIN):], **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "request", reroute)
    try:
        yield
    finally:
        await runner.cleanup()


def _adapter(tmp_path, secret=KEY):
    store = EngineStateStore(tmp_path / "state")
    store.prepare_instance("searchapi")
    ref = store.store_api_key(secret, vendor="searchapi", protocol="search", base_url=None)
    return CLIProxyEngineAdapter(state_store=store), ref


def test_searchapi_catalog_row_is_valid_and_opt_in():
    catalog = json.loads(Path("vibe/data/api_key_vendors.json").read_text(encoding="utf-8"))
    schema = json.loads(Path("vibe/data/api_key_vendors.schema.json").read_text(encoding="utf-8"))
    Draft7Validator(schema).validate(catalog)

    entry = api_key_vendors.api_key_vendor_entry("searchapi")
    assert entry is not None and entry.protocol == "search"
    assert not entry.built_in and entry.source_id is None
    service = _service()
    assert service["tool_only"] is True and "auto_enroll" not in service
    assert service["service_id"] == "searchapi/search"
    assert service["endpoint"] == f"{ORIGIN}/api/v1/search"
    assert service["auth"] == "bearer"


def test_searchapi_request_has_no_result_count():
    assert search_request(_service(), "python asyncio", 3) == {"engine": "google", "q": "python asyncio"}


def test_searchapi_maps_organic_results_and_trims_to_the_saved_limit():
    mapped = _map(_body(ROW, {**ROW, "link": "https://example.org/extra"}), results=1)
    assert mapped.record == {"status": "completed", "sources": [{
        "url": ROW["link"], "title": ROW["title"], "snippet": ROW["snippet"], "page_age": ROW["date"],
    }]}
    assert mapped.billable is True
    assert mapped.cost == HostedCost(basis="list", usd=_service()["price"]["usd_per_1k"] / 1000)


@pytest.mark.parametrize(("change", "title"), [
    ({"link": GOTO}, "Coroutines and tasks (docs.python.org)"),
    ({"link": "https://google.com/goto?url=x"}, "Coroutines and tasks (docs.python.org)"),
    ({"link": GOTO, "domain": None}, "Coroutines and tasks"),
    ({"link": GOTO, "domain": "  "}, "Coroutines and tasks"),
    ({"link": GOTO, "domain": 7}, "Coroutines and tasks"),
    ({"link": GOTO, "title": "T" * 400}, "T" * 282 + " (docs.python.org)"),
    ({"link": GOTO, "title": None}, None),
    ({}, "Coroutines and tasks"),
    ({"link": "https://www.google.com/search?q=x"}, "Coroutines and tasks"),
    ({"link": "https://notgoogle.com/goto?url=x"}, "Coroutines and tasks"),
])
def test_searchapi_names_the_site_of_a_redirect_link(change, title):
    """A google.com/goto link stays as returned; only its title says which site it belongs to."""
    row = {**ROW, **change}
    source, = _map(_body(row)).record["sources"]
    assert source["url"] == row["link"]
    assert source.get("title") == title
    assert len(source.get("title") or "") <= 300


@pytest.mark.parametrize(("body", "code"), [
    # A finished search that found nothing.
    ({"search_metadata": {"status": "Success"}, "error": NO_RESULTS}, None),
    ({"error": NO_RESULTS}, None),
    ({"search_metadata": {"status": "Success"}}, None),
    ({"search_metadata": {}}, None),
    (_body(), None),
    # A failure reported inside a 200 body.
    ({"search_metadata": {"status": "Processing"}}, "service_unavailable"),
    (_body(ROW, status="Error"), "service_unavailable"),
    ({"search_metadata": {"status": "Error"}, "error": NO_RESULTS}, "service_unavailable"),
    ({"search_metadata": {"status": "Success"}, "error": PROVIDER_TEXT}, "service_unavailable"),
    (_body(ROW, error=PROVIDER_TEXT), "service_unavailable"),
    ({"error": {"message": PROVIDER_TEXT}}, "service_unavailable"),
    # A body that is not a search response, or holds no usable row.
    ({}, "service_unreadable"),
    ({"message": PROVIDER_TEXT}, "service_unreadable"),
    ([], "service_unreadable"),
    (b"<html>", "service_unreadable"),
    ({"search_metadata": {"status": "Success"}, "organic_results": {}}, "service_unreadable"),
    (_body({**ROW, "link": "javascript:alert(1)"}, {"title": "No link"}), "service_unreadable"),
])
def test_searchapi_in_body_outcomes(body, code):
    mapped = _map(body)
    if code is None:
        assert mapped.record == {"status": "completed", "sources": []}
        assert mapped.billable is True and mapped.cooling is False
        return
    assert mapped.record["status"] == "failed" and mapped.record["error_code"] == code
    assert mapped.cooling is True and mapped.blocker is None
    assert PROVIDER_TEXT not in json.dumps(mapped.record)
    if code == "service_unavailable":
        assert mapped.billable is False and mapped.uncertain is False
        assert mapped.cost == HostedCost(basis="list", usd=0)


def test_searchapi_skips_an_unusable_row_and_keeps_the_rest():
    mapped = _map(_body({**ROW, "link": "ftp://example.org/x"}, {"title": "No link"}, "text", ROW))
    assert [source["url"] for source in mapped.record["sources"]] == [ROW["link"]]


@pytest.mark.parametrize(("status", "code", "blocker", "cooling"), [
    (400, "service_unavailable", None, True),
    (401, "service_key_invalid", "models.source.needs_action.credential_revoked", False),
    (403, "service_unavailable", None, True),
    (429, "service_unavailable", None, True),
    (500, "service_unavailable", None, True),
])
def test_searchapi_http_failures_never_quote_the_provider(status, code, blocker, cooling):
    mapped = _map({"error": PROVIDER_TEXT}, status=status)
    assert mapped.record["error_code"] == code
    assert (mapped.blocker, mapped.cooling, mapped.billable) == (blocker, cooling, False)
    assert PROVIDER_TEXT not in json.dumps(mapped.record)


def test_searchapi_too_long_query_does_not_cool_the_service():
    """The query travels in the URL: the edge answers an oversized one with an HTML 414."""
    mapped = _map(b"<html>Request-URI Too Large</html>", status=414)
    assert mapped.record["error_code"] == "service_refused"
    assert mapped.cooling is False and mapped.billable is False
    assert "html" not in json.dumps(mapped.record)


@pytest.mark.asyncio
async def test_searchapi_adapter_sends_one_get_with_a_bearer_key(tmp_path, monkeypatch):
    calls = []

    async def peer(request):
        calls.append((request.method, request.path, dict(request.query), dict(request.headers), await request.read()))
        return web.json_response(_body(ROW))

    adapter, ref = _adapter(tmp_path)
    query = "c++ & site:python.org 協程"
    async with _peer(monkeypatch, peer):
        response = await adapter.search(
            "src_searchapi", "searchapi", "searchapi/search", ref, search_request(_service(), query, 5),
        )
        missing = await adapter.search("src_searchapi", "searchapi", "searchapi/search", None, {"q": "x"})
        other = await adapter.search("src_searchapi", "searchapi", "other/search", ref, {"q": "x"})
    assert response.http_status == 200 and not response.error
    assert missing.error == other.error == "invalid_endpoint"
    (method, path, params, headers, body), = calls
    assert (method, path, body) == ("GET", "/api/v1/search", b"")
    assert params == {"engine": "google", "q": query}
    assert headers["Authorization"] == f"Bearer {KEY}" and "x-api-key" not in {name.lower() for name in headers}


@pytest.mark.asyncio
async def test_searchapi_redirect_does_not_carry_the_key_away(tmp_path, monkeypatch):
    paths = []

    async def peer(request):
        paths.append(request.path)
        return web.Response(status=302, headers={"Location": "/elsewhere"})

    adapter, ref = _adapter(tmp_path)
    async with _peer(monkeypatch, peer):
        response = await adapter.search("src_searchapi", "searchapi", "searchapi/search", ref, {"q": "x"})
    assert paths == ["/api/v1/search"] and response.error == "redirect"


@pytest.mark.asyncio
@pytest.mark.parametrize("secret", ["line\nbreak", "carriage\rreturn", "nul\0byte"])
async def test_searchapi_key_that_cannot_be_a_header_sends_nothing(tmp_path, monkeypatch, caplog, secret):
    calls = []

    async def peer(request):
        calls.append(request.path)
        return web.json_response(_body(ROW))

    adapter, ref = _adapter(tmp_path, secret)
    async with _peer(monkeypatch, peer):
        response = await adapter.search("src_searchapi", "searchapi", "searchapi/search", ref, {"q": "x"})
    assert calls == [] and response.http_status is None and response.body is None
    assert secret not in repr(response) and secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "outcome"), [(200, "pass"), (401, "invalid"), (429, "unknown"), (500, "unknown")])
async def test_searchapi_key_check_runs_no_search(tmp_path, monkeypatch, status, outcome):
    calls = []

    async def peer(request):
        calls.append((request.method, request.path, request.headers["Authorization"]))
        return web.json_response({"error": PROVIDER_TEXT} if status != 200 else {"account": {}}, status=status)

    adapter, ref = _adapter(tmp_path)
    entry = api_key_vendors.api_key_vendor_entry("searchapi")
    async with _peer(monkeypatch, peer):
        check = await adapter.check_search_credential(ref, {"vendor": "searchapi", **entry.search})
    assert check.outcome == outcome
    assert calls == [("GET", "/api/v1/me", f"Bearer {KEY}")]


@pytest.mark.asyncio
async def test_searchapi_is_absent_until_added_then_answers_through_the_chain(tmp_path, monkeypatch):
    """Nothing reaches SearchApi before the user adds a key; a refused key adds nothing."""
    calls = []

    async def peer(request):
        calls.append((request.path, dict(request.query)))
        if request.headers["Authorization"] != f"Bearer {KEY}":
            return web.json_response({"error": PROVIDER_TEXT}, status=401)
        return web.json_response(_body({**ROW, "link": GOTO}))

    config = V2Config.default()
    config.model_hub.enabled = True
    config.save()
    store = V2ModelHubConfigStore()
    engine = EngineStateStore(tmp_path / "state")
    engine.prepare_instance("searchapi-chain")
    service = ModelHubService(
        store=store, adapter=CLIProxyEngineAdapter(state_store=engine), events=BoundedEventLog(tmp_path / "events.json"),
    )

    def chain():
        loaded = ModelHubConfig.from_payload(store.load().to_payload())
        return [slot.source_id for slot in service.freeze_turn_hosted_tools(loaded).executors["web_search"]]

    async with _peer(monkeypatch, peer):
        before = chain()
        assert before == ["src_exakeyless"] and not calls
        web_search = service.hosted_tools_status()["hosted_tools"]["tools"][0]
        vendor = next(row for row in web_search["service_vendors"] if row["id"] == "searchapi")
        assert vendor["source_ids"] == []

        with pytest.raises(ModelHubError) as refused:
            await service.create_source({"kind": "api_key", "vendor": "searchapi", "protocol": "search", "key": "wrong-key"})
        assert "wrong-key" not in str(refused.value) and PROVIDER_TEXT not in str(refused.value)
        assert chain() == before and store.load().sources == []

        created = await service.create_source({"kind": "api_key", "vendor": "searchapi", "protocol": "search", "key": KEY})
        source_id = created["source"]["id"]
        assert KEY not in json.dumps(created)
        assert source_id in chain()
        assert [path for path, _ in calls] == ["/api/v1/me", "/api/v1/me"]

        order = [source_id, "src_exakeyless"]
        await service.set_hosted_tool("web_search", {"executor_order": order, "services": {source_id: {"results": 3}}})
        result = await service.run_hosted_tool(
            "web_search", {"arguments": {"query": "asyncio"}},
            turn=service.freeze_turn_hosted_tools(store.load()),
        )
    assert calls[-1] == ("/api/v1/search", {"engine": "google", "q": "asyncio"}) and len(calls) == 3
    assert result["record"]["status"] == "completed"
    assert result["record"]["sources"] == [{
        "url": GOTO, "title": "Coroutines and tasks (docs.python.org)",
        "snippet": ROW["snippet"], "page_age": ROW["date"],
    }]
    assert result["execution"]["executor_origin"] == {
        "provider": "searchapi", "api": "search_api", "model": "searchapi/search",
    }
    assert KEY not in json.dumps(result)
