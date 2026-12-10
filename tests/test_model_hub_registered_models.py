"""The same retained inventory can yield different choices as the engine registry changes."""
from dataclasses import replace

import pytest

from config.v2_config import ModelHubBackendModelConfig, ModelHubModelConfig
from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
from tests.test_model_hub_l3 import _service, _source


@pytest.mark.asyncio
async def test_registered_subscription_models_are_picker_evidence_not_catalog_edits(tmp_path, monkeypatch):
    high, tiered = "gemini-3.8-flash-high", "gemini-3.8-flash-tiered"
    gemini = replace(_source("src_geminireg", "Gemini", model_id=high, vendor="gemini", protocol="openai_chat"),
                     kind="subscription", billing="monthly")
    gemini.models.append(ModelHubModelConfig(id=tiered, provenance="discovered"))
    service = _service(tmp_path, sources=[gemini])
    config = service.store.load()
    agent = config.agents["vibey"]
    agent.models = [ModelHubBackendModelConfig(id=name, origin="provider") for name in (high, tiered)]
    agent.sources.order = [gemini.id]
    service.models_dev_catalog = lambda: {}
    original = config.to_payload()
    live = {tiered}

    async def registry():
        return {gemini.id: frozenset(live)}

    monkeypatch.setattr(service.adapter, "registered_source_models", registry, raising=False)
    for expected in ([tiered], [high, tiered]):
        sources = await dispatch_model_hub_rpc(service, "list_sources", {})
        assert [model["id"] for model in sources[0]["models"]] == expected
        view = await dispatch_model_hub_rpc(service, "get_agent_sources", {"backend": "vibey"})
        assert [row["id"] for row in view["catalog_models"] if row["routeable"]] == expected
        assert [row["model_id"] for row in view["model_supply"] if row["has_runnable_hop"]] == expected
        materialized = await service.read_agent_sources("vibey", for_picker=False)
        assert [row["id"] for row in materialized["catalog_models"] if row["routeable"]] == [high, tiered]
        assert service.store.load().to_payload() == original
        live.add(high)
