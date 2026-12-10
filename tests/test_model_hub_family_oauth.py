"""First ordinary OAuth listing retains admission and family status, even with no rows."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from core.handlers.model_hub.families import evidence
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.client import EngineClientError
from vibe.model_hub_runtime.state import EngineStateStore
from tests.test_model_hub_api import _service


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["complete", "unavailable"])
async def test_initial_oauth_empty_listing_survives_admission_commit_and_cold_read(tmp_path, status):
    service, store, control = _service(tmp_path)
    flow = (await service.oauth_start({"vendor": "gemini", "channel": "hub"}))["flow"]["flow_id"]
    state = EngineStateStore(tmp_path / "engine")
    name = "fixture-gemini.json"
    ref = state.bind_oauth_credential("src_fixture123", "gemini", name)
    calls = []

    class Client:
        def management_request(self, method, path):
            assert (method, path) == ("GET", "/auth-files")
            return {"files": [{"name": name, "auth_index": "test-index", "provider": "antigravity"}]}

        def credential_models_v8(self, auth_name, *, timeout):
            assert auth_name == name
            calls.append(auth_name)
            return {
                "models": [],
                "model_family_status": status,
                **({"model_families": []} if status == "complete" else {}),
            }

    supervisor = Mock(lifecycle=None, _published_release=None)
    supervisor.client.return_value = Client()
    runtime = CLIProxyEngineAdapter(supervisor=supervisor, state_store=state)
    control.flows[flow] = replace(control.flows[flow], state="success", credential_ref=ref)
    control.observe_source = runtime.observe_source
    await service.oauth_status(flow)
    source = store.config.sources[0]
    assert calls == [name]
    # Drop memoized file reads: neither a running engine nor an in-memory observation is required.
    from core.handlers.model_hub.families import _load

    _load.cache_clear()
    assert evidence(source) == {
        "first_candidate": {"status": status, "models": []},
        "latest": {"status": status, "models": []},
    }
    replacement = state.bind_oauth_credential(source.id, "gemini", "renewed.json")
    name = "renewed.json"
    flow = (await service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]["flow_id"]
    control.flows[flow] = replace(control.flows[flow], state="success", credential_ref=replacement)
    control.discover_models = runtime.discover_models
    result = await service.oauth_status(flow)
    assert result["source"]["credential_ref"] == replacement and result["source"]["state"]["status"] == "standby"
    assert calls == ["fixture-gemini.json", "renewed.json"]
    _load.cache_clear()
    assert evidence(store.config.sources[0]) == {
        "first_candidate": {"status": status, "models": []},
        "latest": {"status": status, "models": []},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "http,code,legacy",
    [
        (404, "unsupported_route", True),
        (404, "credential_missing", False),
        (401, None, False),
        (503, None, False),
        (None, "invalid_json", False),
    ],
)
async def test_only_unsupported_models_route_retries_legacy(tmp_path, http, code, legacy):
    state = EngineStateStore(tmp_path / "engine")
    name = "fixture.json"
    ref = state.bind_oauth_credential("src_fixture123", "gemini", name)
    supervisor = Mock(lifecycle=None, _published_release=None)
    client = supervisor.client.return_value
    client.credential_models_v8.side_effect = EngineClientError("fixture", status_code=http, error_code=code)
    client.management_request.return_value = {
        "models": [{"id": "literal", "selectable": "no"}],
        "model_family_status": "complete",
        "model_families": [],
    }
    runtime = CLIProxyEngineAdapter(supervisor=supervisor, state_store=state)
    if legacy:
        rows = await runtime.discover_models("gemini", "openai_chat", None, ref)
        assert rows.family_status is None and rows[0].selectable == "unknown"
    else:
        with pytest.raises(EngineClientError):
            await runtime.discover_models("gemini", "openai_chat", None, ref)
    assert client.management_request.call_count == int(legacy)
    assert client.credential_models_v8.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("gin", [True, False])
async def test_only_gin_404_falls_back_on_loopback(tmp_path, gin):
    from aiohttp import web
    from vibe.model_hub_runtime.client import EngineClient, EngineConnection

    requests = []

    async def reply(request):
        requests.append(request.path)
        if request.path == "/v8/management/credentials/models":
            if gin:
                return web.Response(status=404, text="404 page not found")
            return web.json_response({"error": "credential not found"}, status=404)
        assert request.path == "/v0/management/auth-files/models"
        return web.json_response({"models": [{"id": "literal"}]})

    app = web.Application()
    app.router.add_get("/{tail:.*}", reply)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        state = EngineStateStore(tmp_path / "engine")
        ref = state.bind_oauth_credential("src_fixture123", "gemini", "fixture.json")
        supervisor = Mock(lifecycle=None, _published_release=None)
        supervisor.client.return_value = EngineClient(
            EngineConnection(f"http://127.0.0.1:{runner.addresses[0][1]}", "fixture", "fixture")
        )
        runtime = CLIProxyEngineAdapter(supervisor=supervisor, state_store=state)
        if gin:
            rows = await runtime.discover_models("gemini", "openai_chat", None, ref)
            assert [m.id for m in rows] == ["literal"] and rows.family_status is None
        else:
            with pytest.raises(EngineClientError) as err:
                await runtime.discover_models("gemini", "openai_chat", None, ref)
            assert err.value.status_code == 404
        assert requests == ["/v8/management/credentials/models"] + (["/v0/management/auth-files/models"] if gin else [])
    finally:
        await runner.cleanup()
