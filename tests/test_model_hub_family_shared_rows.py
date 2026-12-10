"""An effort is offered only on its own suppliers; a stored row is edited only once."""

from dataclasses import replace

import pytest

from config import paths
from config.v2_config import ModelHubBackendModelConfig, ModelHubRouteConfig, ModelHubRouteHopConfig, V2Config
from core.handlers.model_hub.capability_evidence import EvidenceFeature
from core.handlers.model_hub.families import record_listing
from core.handlers.model_hub.service import ModelHubError, V2ModelHubConfigStore
from tests.test_model_hub_credential_families import Listing, Row, setup
from tests.test_model_hub_family_boundaries import send
from tests.test_model_hub_family_transport import FAMILY
from tests.test_model_hub_hosted_tools_config import _refuse


def persist(service):
    cfg = service.store.load()
    for a in cfg.agents.values():
        a.routes = {key: v for key, v in a.routes.items() if key in {m.id for m in a.models}}
    v2 = V2Config.default()
    v2.model_hub = cfg
    v2.save()
    service.store = V2ModelHubConfigStore()


def supplies(tmp_path, another_low):
    service, (one, two) = setup(tmp_path)
    one.models.append(replace(one.models[0], id="member-high"))
    two.models[0].id = "second-low"
    two.models.append(replace(two.models[0], id="unrelated"))
    record_listing(
        one,
        Listing(
            [
                Row("opaque-a", family_id=FAMILY, family_level="low"),
                Row("member-high", family_id=FAMILY, family_level="high"),
            ]
        ),
    )
    if another_low:
        record_listing(two, Listing([Row("second-low", family_id=FAMILY, family_level="low"), Row("unrelated")]))
    agent = service.store.load().agents["codex"]
    agent.mode = "hub"
    agent.sources.order = [one.id, two.id]
    agent.models = [ModelHubBackendModelConfig(id=i, origin="provider") for i in ["opaque-a", "unrelated", "literal"]]
    agent.routes["literal"] = ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(two.id, "unrelated"),))
    persist(service)
    _refuse(service, one, "opaque-a", EvidenceFeature.effort("low"))
    return service, one, two


@pytest.mark.asyncio
@pytest.mark.parametrize("another_low", [False, True])
async def test_offer_matches_exact_dispatch(tmp_path, another_low):
    service, one, two = supplies(tmp_path, another_low)
    before = paths.get_config_path().read_bytes()
    row = next(m for m in (await service.read_agent_sources("codex"))["catalog_models"] if m["id"] == FAMILY)
    offer = [e for e in row["reasoning_efforts"] if e not in row["effort_menu"]["omitted"]]
    assert offer == (["low", "high"] if another_low else ["high"])
    assert await send(service, FAMILY, "low") == (
        (two.id, "second-low", "codex") if another_low else "effort_unsupported"
    )
    assert await send(service, FAMILY, "high") == (one.id, "member-high", "codex")
    for selection in ["unrelated", "literal"]:
        assert await send(service, selection, "high") == (two.id, "unrelated", "codex")
    assert (one.id, "opaque-a", "codex") not in service.adapter.invocations
    assert paths.get_config_path().read_bytes() == before


@pytest.mark.asyncio
async def test_literal_menu_without_family_declaration(tmp_path):
    service, (source, _) = setup(tmp_path)
    agent = service.store.load().agents["codex"]
    agent.mode = "hub"
    agent.sources.order = [source.id]
    agent.models = [ModelHubBackendModelConfig(id="opaque-a", origin="provider", reasoning_efforts=["low", "high"])]
    persist(service)
    before = paths.get_config_path().read_bytes()
    row = next(r for r in (await service.read_agent_sources("codex"))["catalog_models"] if r["id"] == "opaque-a")
    assert row["reasoning_efforts"] == ["low", "high"] and row["effort_menu"]["omitted"] == []
    assert await send(service, "opaque-a", "low") == (source.id, "opaque-a", "codex")
    assert paths.get_config_path().read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("case", ["one-edit", "same", "disjoint", "conflict"])
async def test_shared_row_save_is_durable_or_atomic(tmp_path, reverse, case):
    service, sources = setup(tmp_path)
    for src, family in zip(sources, ["family-a", "family-b"]):
        record_listing(src, Listing([Row("opaque-a", family_id=family, family_level="low")]))
    service.store.load().agents["vibey"].models[0].max_output_tokens = 100
    persist(service)
    before = paths.get_config_path().read_bytes()
    baseline = service.backend_catalog_models("vibey")
    assert [r["id"] for r in baseline] == ["family-a", "family-b"]
    if reverse:
        baseline.reverse()
    desired = [dict(r) for r in baseline]
    for r in desired:
        if r["id"] == "family-a" or case == "same":
            r["max_output_tokens"] = 200
        elif case == "conflict":
            r["max_output_tokens"] = 300
        elif case == "disjoint":
            r["context_window"] = 4096
    if case == "conflict":
        with pytest.raises(ModelHubError) as error:
            await service.set_agent_models("vibey", baseline, desired)
        assert (error.value.code, error.value.status) == ("backend_model_conflict", 409)
        assert "max_output_tokens" in str(error.value.data)
        assert paths.get_config_path().read_bytes() == before
    else:
        await service.set_agent_models("vibey", baseline, desired)
    [raw] = V2ModelHubConfigStore().load().agents["vibey"].models
    assert (raw.id, raw.max_output_tokens) == ("opaque-a", 100 if case == "conflict" else 200)
    if case == "disjoint":
        assert raw.context_window == 4096
