"""MH-SEARCH-SERVICES-001: keyed SearchApi search, absent until the user adds a key.

A synthetic HTTP peer covers the catalog row, the GET request, the key check,
result mapping, and the outcomes SearchApi reports inside a 200 body.
"""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from jsonschema import Draft7Validator

from config.v2_config import KEYLESS_EXA_SOURCE_ID as FREE
from config.v2_config import ModelHubConfig, V2Config
from core.agent_core.messages import HostedCost
from core.handlers.model_hub.adapter import SearchResponse
from core.handlers.model_hub.events import BoundedEventLog
from core.handlers.model_hub.search_services import map_response, search_request
from core.handlers.model_hub.service import ModelHubError, ModelHubService, V2ModelHubConfigStore
from vibe.model_hub_runtime import api_key_vendors
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.state import EngineStateStore
from tests.test_model_hub_api import _service as _hub
from tests.test_model_hub_search_settings import DEEPSEEK, EXA, MODEL, TAVILY, _config, _source, _web

ORIGIN = "https://www.searchapi.io"
KEY = "test-secret-value"
GOTO = "https://www.google.com/goto?url=CAESabc123"
NO_RESULTS = "Google didn't return any results."
PROVIDER_TEXT = "provider detail that must stay private"

# The documented answer of GET /api/v1/me, shortened.
ACCOUNT = {"account": {"current_month_usage": 4800, "monthly_allowance": 10000}, "api_usage": {"searches_this_hour": 2}}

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


def test_searchapi_redirect_link_and_title_stay_as_returned():
    source, = _map(_body({**ROW, "link": GOTO})).record["sources"]
    assert (source["url"], source["title"]) == (GOTO, ROW["title"])


@pytest.mark.parametrize("body", [
    {"search_metadata": {"status": "Success"}, "error": NO_RESULTS},
    {"error": NO_RESULTS},
    {"search_metadata": {"status": "Success"}},
    _body(),
])
def test_searchapi_finished_search_that_found_nothing(body):
    mapped = _map(body)
    assert mapped.record == {"status": "completed", "sources": []}
    assert (mapped.billable, mapped.uncertain, mapped.cooling, mapped.authenticated) == (True, False, False, True)


@pytest.mark.parametrize("body", [
    {"search_metadata": {}},
    {"search_metadata": {"status": None}},
    {"search_metadata": {"status": "Processing"}},
    {"search_metadata": {"status": ["Success"]}},
    {"organic_results": [ROW]},
    _body(ROW, status="Error"),
    {"search_metadata": {"status": "Error"}, "error": NO_RESULTS},
    {"search_metadata": {"status": "Success"}, "error": PROVIDER_TEXT},
    _body(ROW, error=PROVIDER_TEXT),
    {"error": {"code": PROVIDER_TEXT, "message": PROVIDER_TEXT}},
    {"message": PROVIDER_TEXT},
    {},
    [],
    b"<html>",
    b"",
])
def test_searchapi_200_without_a_clear_success_is_not_a_finished_search(body):
    mapped = _map(body)
    assert mapped.record["status"] == "failed" and mapped.record["error_code"] == "service_unreadable"
    assert mapped.cooling is True and mapped.blocker is None
    # What the provider charged is unknown, and nothing proved the key.
    assert (mapped.billable, mapped.uncertain, mapped.cost, mapped.authenticated) == (False, True, None, False)
    assert PROVIDER_TEXT not in json.dumps(mapped.record)


@pytest.mark.parametrize("body", [
    {"search_metadata": {"status": "Success"}, "organic_results": {}},
    _body({**ROW, "link": "javascript:alert(1)"}, {"title": "No link"}),
])
def test_searchapi_finished_search_without_a_usable_row_is_unreadable(body):
    mapped = _map(body)
    assert mapped.record["error_code"] == "service_unreadable" and mapped.cooling is True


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


@pytest.mark.parametrize("body", [
    b"<html>Request-URI Too Large</html>",
    {"error": PROVIDER_TEXT},
    {"error": {"message": PROVIDER_TEXT}},
    {"message": PROVIDER_TEXT},
    {"detail": PROVIDER_TEXT},
])
def test_searchapi_too_long_query_does_not_cool_the_service_or_quote_the_answer(body):
    """The query travels in the URL: an oversized one is answered with a 414."""
    mapped = _map(body, status=414)
    assert mapped.record == {
        "status": "failed", "sources": [],
        "error": "hostedTools.errorCode.service_refused", "error_code": "service_refused",
    }
    assert mapped.cooling is False and mapped.billable is False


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
async def test_searchapi_dropped_connection_is_one_request_with_an_uncertain_cost(tmp_path, monkeypatch):
    """The HTTP client would repeat a GET by itself, and a search may be charged each time."""
    paths = []

    async def peer(request):
        paths.append(request.path)
        if len(paths) == 1:
            request.transport.close()
        return web.json_response(_body(ROW))

    adapter, ref = _adapter(tmp_path)
    async with _peer(monkeypatch, peer):
        response = await adapter.search(
            "src_searchapi", "searchapi", "searchapi/search", ref, {"q": "x"}, on_sent=lambda: None,
        )
    assert paths == ["/api/v1/search"]
    assert (response.http_status, response.error, response.on_sent_fired) == (None, "connection", True)
    mapped = map_response(_service(), response, sent=True, results=5, say=_say)
    assert (mapped.billable, mapped.uncertain, mapped.cost) == (False, True, None)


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
@pytest.mark.parametrize(("status", "body", "outcome"), [
    (200, ACCOUNT, "pass"),
    (200, {"account": {"current_month_usage": 0}}, "pass"),
    (200, {"error": PROVIDER_TEXT}, "unknown"),
    (200, {"account": {}}, "unknown"),
    (200, {"account": {"current_month_usage": None}}, "unknown"),
    (200, {"account": {"current_month_usage": True}}, "unknown"),
    (200, {"account": PROVIDER_TEXT}, "unknown"),
    (200, {}, "unknown"),
    (200, [], "unknown"),
    (401, {"error": PROVIDER_TEXT}, "invalid"),
    (429, {"error": PROVIDER_TEXT}, "unknown"),
    (500, ACCOUNT, "unknown"),
])
async def test_searchapi_key_check_needs_account_information_and_runs_no_search(
    tmp_path, monkeypatch, status, body, outcome,
):
    calls = []

    async def peer(request):
        calls.append((request.method, request.path, request.headers["Authorization"]))
        return web.json_response(body, status=status)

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
        return web.json_response(ACCOUNT if request.path.endswith("/me") else _body({**ROW, "link": GOTO}))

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
        assert chain() == [*before, source_id]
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
        "url": GOTO, "title": ROW["title"],
        "snippet": ROW["snippet"], "page_age": ROW["date"],
    }]
    assert result["execution"]["executor_origin"] == {
        "provider": "searchapi", "api": "search_api", "model": "searchapi/search",
    }
    assert KEY not in json.dumps(result)


SEARCHAPI = "src_searchapi01"


def _with_searchapi(web_search=None):
    """The settings fixture's services plus SearchApi, listed first so that only the rule can put it last."""
    base = _config().to_payload()
    return ModelHubConfig.from_payload({
        **base, "sources": [_source(SEARCHAPI, "searchapi"), *base["sources"]],
        "hosted_tools": {"web_search": web_search or {}},
    })


@pytest.mark.parametrize(("web_search", "order"), [
    # No saved order: behind the added services, DeepSeek and the free built-in one, before the models.
    ({"service_order": [SEARCHAPI, TAVILY, EXA]}, [TAVILY, EXA, DEEPSEEK, FREE, SEARCHAPI, MODEL]),
    # A saved order keeps every place it gives, also to a service behind a model.
    ({"executor_order": [EXA, MODEL, TAVILY], "executor_order_kinds": {EXA: "service", MODEL: "model", TAVILY: "service"},
      "service_order": [SEARCHAPI, TAVILY, EXA]}, [EXA, DEEPSEEK, FREE, MODEL, TAVILY, SEARCHAPI]),
    # The user's own choice of place wins.
    ({"executor_order": [SEARCHAPI, EXA], "executor_order_kinds": {SEARCHAPI: "service", EXA: "service"}},
     [SEARCHAPI, EXA, TAVILY, DEEPSEEK, FREE, MODEL]),
])
def test_searchapi_joins_behind_every_other_service_until_the_user_moves_it(tmp_path, web_search, order):
    service, store, _ = _hub(tmp_path)
    store.config = _with_searchapi(web_search)
    web_status = _web(service)
    assert web_status["effective_order"] == order
    assert web_status["service_vendors"][-1]["id"] == "searchapi"
    store.config.sources = [row for row in store.config.sources if row.id != SEARCHAPI]
    assert _web(service)["effective_order"] == [source_id for source_id in order if source_id != SEARCHAPI]


@pytest.mark.asyncio
@pytest.mark.parametrize(("response", "code"), [
    (SearchResponse(200, {}, b'{"search_metadata": {}}'), "service_unreadable"),
    (SearchResponse(200, {}, json.dumps({"error": {"code": PROVIDER_TEXT}}).encode()), "service_unreadable"),
    (SearchResponse(200, {}, None, "connection"), "service_unreadable"),
    (SearchResponse(414, {}, json.dumps({"error": {"code": PROVIDER_TEXT, "message": PROVIDER_TEXT}}).encode()),
     "service_refused"),
])
async def test_searchapi_unfinished_search_asks_the_next_service_and_logs_no_provider_words(
    tmp_path, monkeypatch, caplog, response, code,
):
    service, store, _ = _hub(tmp_path)
    store.config = _with_searchapi({
        "executor_order": [SEARCHAPI, EXA], "executor_order_kinds": {SEARCHAPI: "service", EXA: "service"},
    })
    pending = store.config.sources[0]
    service._mark_source_unverified(pending)
    marked = pending.verification_pending
    assert marked is not None
    asked = []

    async def search(source_id, vendor, service_id, credential_ref, request, *, on_sent):
        asked.append(source_id)
        await on_sent()
        if source_id == SEARCHAPI:
            return response
        return SearchResponse(200, {}, json.dumps({"results": [{"url": "https://example.test/a", "title": "A"}]}).encode())

    monkeypatch.setattr(service.adapter, "search", search, raising=False)
    caplog.set_level(logging.WARNING, logger="core.handlers.model_hub.service_diagnostics")
    result = await service.run_hosted_tool(
        "web_search", {"arguments": {"query": "asyncio"}}, turn=service.freeze_turn_hosted_tools(store.load()),
    )
    assert asked == [SEARCHAPI, EXA]
    assert result["record"]["status"] == "completed"
    first = result["record"]["attempts"][0]
    assert first["error_code"] == code
    # An uncertain cost is left out; a refusal before the search ran costs nothing.
    assert first.get("cost") == ({"basis": "list", "usd": 0} if code == "service_refused" else None)
    usage = next(row for row in service.usage_summary(days=7)["services"] if row["service_id"] == "searchapi/search")
    assert usage["requests"] == 1 and usage["billable_requests"] == 0
    assert usage["uncertain_requests"] == (0 if code == "service_refused" else 1)
    assert next(row for row in store.load().sources if row.id == SEARCHAPI).verification_pending == marked
    message, = [row.getMessage() for row in caplog.records if row.name == "core.handlers.model_hub.service_diagnostics"]
    assert f"error_code={code}" in message
    assert PROVIDER_TEXT not in json.dumps(result) and PROVIDER_TEXT not in caplog.text
