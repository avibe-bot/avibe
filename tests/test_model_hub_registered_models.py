"""The same retained inventory can yield different choices as the engine registry changes."""
from dataclasses import replace

import pytest

from config.v2_config import ModelHubBackendModelConfig, ModelHubModelConfig
from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
from tests.test_model_hub_l3 import _canonicalize_fixed_test_routes, _service, _source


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


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["list_sources", "get_agent_sources", "agent_model_candidates"])
@pytest.mark.parametrize("listing", ["unknown", "missing", "known-empty"])
async def test_only_known_bindings_narrow_retained_choices(tmp_path, monkeypatch, operation, listing):
    sources = [replace(_source(f"src_{name}", name, model_id=model, vendor="gemini", protocol="openai_chat"),
                       kind="subscription", billing="monthly")
               for name, model in [("first", "gemini-first"), ("second", "gemini-second")]]
    service = _service(tmp_path, sources=sources)
    agent = service.store.load().agents["vibey"]
    agent.sources.order = [s.id for s in sources]
    agent.models = [ModelHubBackendModelConfig(id=s.models[0].id, origin="provider") for s in sources]
    service.models_dev_catalog = lambda: {}
    monkeypatch.setattr(service, "request_inventory_refresh", lambda: None)

    async def choices():
        result = await dispatch_model_hub_rpc(service, operation, {"backend": "vibey"})
        if operation == "list_sources":
            return [m["id"] for source in result for m in source["models"]]
        if operation == "get_agent_sources":
            return [m["id"] for m in result["catalog_models"] if m["routeable"]]
        return [m["id"] for m in result["in_list"] if m["suppliers"]]

    retained = await choices()  # No registry reader: the original inventory-based projection.
    assert retained == ["gemini-first", "gemini-second"]

    async def registry():
        if listing == "unknown":
            return None
        if listing == "missing":
            return {sources[0].id: frozenset(["gemini-first"])}
        return {sources[0].id: frozenset()}  # Only this binding is known empty.

    monkeypatch.setattr(service.adapter, "registered_source_models", registry, raising=False)
    assert await choices() == (["gemini-second"] if listing == "known-empty" else retained)


@pytest.mark.asyncio
@pytest.mark.parametrize("addition", [{"origin": "manual"}, {"origin": "models_dev", "models_dev_id": "gemini-typed"}])
async def test_catalog_save_reply_matches_picker_and_preserves_explicit_choices(tmp_path, monkeypatch, addition):
    stale, manual, typed = "gemini-stale", "gemini-source-manual", "gemini-typed"
    source = replace(_source("src_finalreg", "Gemini", model_id=stale, vendor="gemini", protocol="openai_chat"),
                     kind="subscription", billing="monthly")
    source.models.append(ModelHubModelConfig(id=manual, provenance="manual"))
    service = _service(tmp_path, sources=[source])
    _canonicalize_fixed_test_routes(service)
    agent = service.store.load().agents["vibey"]
    agent.sources.order = [source.id]
    agent.models = [ModelHubBackendModelConfig(id=name, origin="provider") for name in (stale, manual)]
    service.models_dev_catalog = lambda: {}

    async def registry():
        return {source.id: frozenset()}

    monkeypatch.setattr(service.adapter, "registered_source_models", registry, raising=False)
    listed = await service.read_sources()
    assert [row["id"] for row in listed[0]["models"]] == [manual]
    baseline = (await service.read_agent_sources("vibey"))["catalog_models"]
    assert [row["id"] for row in baseline if row["routeable"]] == [manual]
    result = await service.set_agent_models("vibey", baseline, [*baseline, {"id": typed, **addition}])
    rows = result["agent"]["catalog_models"]
    assert [row["id"] for row in rows if row["routeable"]] == [manual, typed]
    assert rows == (await service.read_agent_sources("vibey"))["catalog_models"]
    assert [row.id for row in service.store.load().agents["vibey"].models] == [stale, manual, typed]
