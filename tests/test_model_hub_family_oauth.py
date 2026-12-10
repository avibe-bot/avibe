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
