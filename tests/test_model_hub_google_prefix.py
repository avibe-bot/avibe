"""Upgrade Google ids without splitting the catalog, routes and future selections."""

import copy
from unittest.mock import AsyncMock

import pytest

from config.v2_config import ModelHubConfig
from core.handlers.model_hub.address_repair import (
    payload_carries_google_model_prefix,
    repair_google_model_prefixes,
)
from tests.test_model_hub_api import _assert_valid, _service
from tests.test_model_hub_l3 import _source

GOOGLE = "src_google001"
RELAY = "src_relay0001"
BARE = "gemini-2.5-flash"
OLD = f"models/{BARE}"


def _hop(source, model):
    return {"source_id": source, "model_id": model}


def _legacy_payload():
    google = _source(GOOGLE, "Google", vendor="gemini", protocol="google", model_id=OLD)
    relay = _source(RELAY, "Relay", protocol="openai_chat", vendor="custom", model_id=BARE)
    relay.base_url = "https://relay.example/v1"
    payload = ModelHubConfig(sources=[google, relay]).to_payload()
    agent = payload["agents"]["opencode"]
    agent["sources"]["order"] = [GOOGLE, RELAY]
    agent["models"] = [{"id": OLD, "origin": "provider", "native_protocol": "openai_responses"}]
    agent["menu"]["checked"] = [OLD]
    return payload


def test_google_ids_merge_without_losing_live_rows_or_a_relay_identity(tmp_path):
    payload = _legacy_payload()
    google, relay = payload["sources"]
    row = google["models"][0]
    row["display_name"] = "Live"
    google["models"].extend([
        {**row, "id": BARE, "retired": True},
        {**row, "id": "models/foo"},
        {**row, "id": "foo", "display_name": "Already active"},
    ])
    relay["models"].append({**row, "id": "models/foo"})
    agent = payload["agents"]["opencode"]
    for name in ("models/foo", BARE, "models/unrelated"):
        agent["models"].append({**agent["models"][0], "id": name, "origin": "manual"})
        agent["menu"]["checked"].append(name)
    agent["removed_model_ids"] = [OLD, "models/foo", BARE, "models/unrelated"]
    agent["routes"] = {
        OLD: {"cache_ttl": "5m", "hops": [_hop(GOOGLE, OLD), _hop(GOOGLE, BARE), _hop(RELAY, BARE)]},
        BARE: {"cache_ttl": "1h", "hops": [_hop(RELAY, BARE)]},
        "models/foo": {"hops": [_hop(RELAY, "models/foo"), _hop(GOOGLE, "models/foo")]},
    }
    payload["hosted_tools"] = {"image_generate": {"enabled": True, "default_model": _hop(GOOGLE, "models/foo")}}
    original = copy.deepcopy(payload)
    ModelHubConfig.from_payload(payload)
    assert payload_carries_google_model_prefix(payload)
    repair, renames = repair_google_model_prefixes(payload)
    assert payload == original
    assert renames == {OLD: BARE}
    assert repair.backends == ("opencode",)
    updated, unchanged = repair.payload["sources"]
    assert unchanged == relay
    assert updated["models"] == [{**row, "id": BARE}, google["models"][-1]]
    assert repair.payload["hosted_tools"]["image_generate"]["default_model"] == _hop(GOOGLE, "foo")
    result = repair.payload["agents"]["opencode"]
    assert result["models"] == agent["models"][1:]
    assert result["menu"]["checked"] == result["removed_model_ids"] == ["models/foo", BARE, "models/unrelated"]
    assert result["routes"] == {
        BARE: {"cache_ttl": "1h", "hops": [_hop(RELAY, BARE), _hop(GOOGLE, BARE)]},
        "models/foo": {"hops": [_hop(RELAY, "models/foo"), _hop(GOOGLE, "foo")]},
    }
    config = ModelHubConfig.from_payload(repair.payload)
    _assert_valid("source.schema.json", config.sources[0].to_payload())
    service, _, _ = _service(tmp_path)
    _assert_valid("agent-supply.schema.json", service._agent_payload(config, config.agents["opencode"]))
    again, renames = repair_google_model_prefixes(repair.payload)
    assert not again.changed and not renames and again.payload == repair.payload


def test_only_a_google_image_default_needs_repair():
    payload = _legacy_payload()
    payload["sources"][0]["models"] = []
    payload["agents"] = {}
    tool = {"enabled": True, "default_model": _hop(RELAY, OLD)}
    payload["hosted_tools"] = {"image_generate": tool}
    assert not payload_carries_google_model_prefix(payload)
    assert not repair_google_model_prefixes(payload)[0].changed
    tool["default_model"] = _hop(GOOGLE, OLD)
    assert payload_carries_google_model_prefix(payload)
    repair, renames = repair_google_model_prefixes(payload)
    assert repair.changed and not renames
    assert repair.payload["hosted_tools"]["image_generate"]["default_model"] == _hop(GOOGLE, BARE)


@pytest.mark.asyncio
async def test_startup_heals_old_menu_and_selections_after_refresh_without_starting_the_engine(tmp_path):
    service, store, adapter = _service(tmp_path)
    payload = _legacy_payload()
    payload["sources"][0]["models"][0]["id"] = BARE
    payload["agents"]["opencode"]["routes"] = {
        OLD: {"hops": [_hop(RELAY, BARE)]},
        "models/unlisted": {"hops": [_hop(GOOGLE, "models/unlisted")]},
    }
    store.config = ModelHubConfig.from_payload(payload)
    service.rename_model_selections = AsyncMock(return_value=1)
    service.backend_catalog_changed = AsyncMock()
    await service.repair_google_model_prefixes(startup=True)
    service.rename_model_selections.assert_awaited_once_with({OLD: BARE, "models/unlisted": "unlisted"})
    agent = store.config.agents["opencode"]
    assert [row.id for row in agent.models] == [BARE]
    assert agent.routes[BARE].hops[0].source_id == RELAY
    assert agent.routes["unlisted"].hops[0].model_id == "unlisted"
    assert not payload_carries_google_model_prefix(store.config.to_payload())
    assert not adapter.synced and not adapter.start_calls and not adapter.ensure_calls
    service.backend_catalog_changed.assert_not_awaited()


@pytest.mark.asyncio
async def test_demand_retries_selections_before_config_and_resyncs_bare_failover_chain(tmp_path):
    service, store, adapter = _service(tmp_path)
    # The same running service can see a legacy config again after an external reload.
    await service.repair_google_model_prefixes()
    store.config = ModelHubConfig.from_payload(_legacy_payload())
    before = store.config.to_payload()
    service.rename_model_selections = AsyncMock(side_effect=RuntimeError("selection write failed"))
    await service.repair_google_model_prefixes(startup=True)
    service.rename_model_selections.assert_awaited_once_with({OLD: BARE})
    assert store.config.to_payload() == before
    assert not adapter.synced

    async def rename(renames):
        assert renames == {OLD: BARE}
        assert store.config.to_payload() == before
        return 1

    service.rename_model_selections = rename
    service.backend_catalog_changed = AsyncMock()
    service._engine_synced = True
    await service._prepare_engine_for_demand(already_synced=True)
    assert [binding.model_ids for binding in adapter.synced[-1]] == [(BARE,), (BARE,)]
    chain = service.agent_chain("opencode", BARE)["chain"]
    assert [(hop["source_id"], hop["model_id"]) for hop in chain] == [(GOOGLE, BARE), (RELAY, BARE)]
    service.backend_catalog_changed.assert_awaited_once_with("opencode")
