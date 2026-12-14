"""A declaration describes an exact registered choice; it never becomes one."""

import json
from dataclasses import replace

import pytest

from config.v2_config import ModelHubBackendModelConfig, ModelHubRouteConfig, ModelHubRouteHopConfig
from core.handlers.model_hub.adapter import DiscoveredModel, ModelInventory, RawOutcomeKind
from core.handlers.model_hub.capability_evidence import EvidenceFeature
from core.handlers.model_hub.member_declarations import evidence, main, record_listing
from tests.test_model_hub_hosted_tools_config import _refuse
from tests.test_model_hub_l3 import _outcome
from tests.test_model_hub_member_dispatch import setup, listing
from vibe.api import _hub_route_menu


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    svc, src = setup(tmp_path)
    monkeypatch.setattr(svc, "_models_dev_descriptions", lambda *a, **kw: {})
    monkeypatch.setattr(svc, "_current_builtin_models", lambda *a: [])
    for agent in svc.store.load().agents.values():
        agent.routes = {}
    return svc, src


@pytest.mark.asyncio
@pytest.mark.parametrize("default", [True, False])
async def test_offer_save_reorder_and_probe_remain_exact(fixture, default, monkeypatch):
    svc, src = fixture
    agent = svc.store.load().agents["vibey"]
    agent.models = []
    rows = [
        replace(m, selectable="no" if m.id == "opaque-low" or (m.family_default and not default) else "unknown")
        for m in listing()
    ]

    def observe(seq):
        record_listing(src, ModelInventory(seq, family_status="complete"))

    observe(rows)
    (offer,) = svc.agent_model_candidates("vibey")["providers"]
    chosen = "opaque-high" if default else "opaque-medium"
    assert (offer["id"], offer["family_id"]) == (chosen, "fixture-family")
    assert offer["family_efforts"] == ["low", "medium", "high", "xhigh"]
    echo = [{k: s[k] for k in ("source_id", "model_id")} for s in offer["suppliers"]]
    assert echo == [{"source_id": src.id, "model_id": chosen}]
    await svc.set_agent_models(
        "vibey",
        [],
        [ModelHubBackendModelConfig(id=chosen, origin="provider").to_payload()],
        expected_suppliers={chosen: echo},
    )
    saved = svc.store.load().to_payload()
    from unittest.mock import AsyncMock

    refreshed = ModelInventory(list(reversed(rows)), family_status="complete")
    monkeypatch.setattr(svc.adapter, "discover_models", AsyncMock(return_value=refreshed), raising=False)
    await svc.refresh_source(src.id)
    after = svc.agent_model_candidates("vibey")
    assert [r["id"] for r in after["in_list"]] == [chosen] and after["providers"] == []
    # A complete refresh can return the same family strongest first.
    assert [r["family_level"] for r in evidence(src)["latest"]["models"]] == ["xhigh", "high", "medium", "low"]
    assert after["in_list"][0]["family_efforts"] == ["low", "medium", "high", "xhigh"]
    assert _hub_route_menu(svc.get_agent_sources("vibey"))[0]["reasoning_efforts"] == ["low", "medium", "high", "xhigh"]
    assert svc.store.load().to_payload()["agents"] == saved["agents"]
    assert "family_id" not in json.dumps(saved)
    svc.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200))
    await svc.probe_agent("vibey", chosen)
    assert [(s, m) for s, m, _ in svc.adapter.invocations] == [(src.id, chosen)]
    (request,) = svc.adapter.requests
    assert not {"reasoning_effort", "reasoning"}.intersection(request)


def test_family_order_preserves_unknown_levels_and_exact_members(fixture):
    svc, src = fixture
    levels = ["xhigh", "z-tier", "high", "low", "a-tier", "medium"]
    rows = [DiscoveredModel(f"opaque-{level}", family_id="fixture-family", family_level=level) for level in levels]
    record_listing(src, ModelInventory(rows, family_status="complete"))
    for row in svc.backend_catalog_models("vibey"):
        assert row["family_efforts"] == ["low", "medium", "high", "xhigh", "z-tier", "a-tier"]
    assert [row["family_level"] for row in evidence(src)["latest"]["models"]] == levels


def test_read_only_diagnostic_and_absent_projection(fixture, monkeypatch, capsys):
    svc, src = fixture
    before = svc.store.load().to_payload()

    def visible():
        return json.dumps(
            [
                svc._source_payload(src),
                svc.backend_catalog_models("vibey"),
                svc.get_agent_sources("vibey"),
                svc.agent_model_candidates("vibey"),
            ],
            sort_keys=False,
        )

    absent = visible()
    record_listing(src, [DiscoveredModel(m.id) for m in listing()])
    assert visible() == absent and not evidence(src).get("first_candidate")
    record_listing(src, listing())
    first = evidence(src)["first_candidate"]
    record_listing(src, ModelInventory([], family_status="unavailable"))
    from core.handlers.model_hub import service

    monkeypatch.setattr(service, "V2ModelHubConfigStore", lambda: svc.store)
    monkeypatch.setattr(service, "ModelHubService", lambda *a, **k: pytest.fail("diagnostic created service"))
    main()
    (observed,) = json.loads(capsys.readouterr().out)
    assert observed["first_candidate"] == json.loads(json.dumps(first)) and observed["latest"] == {
        "models": [],
        "status": "unavailable",
    }
    assert not svc.adapter.invocations and svc.store.load().to_payload() == before


def test_exact_route_refusals_and_literal_or_custom_ids(fixture):
    svc, src = fixture
    cfg = svc.store.load()
    agent = cfg.agents["vibey"]
    record_listing(src, listing())
    _refuse(svc, src, "opaque-high", EvidenceFeature.effort("high"))
    menu = {r["value"]: r for r in _hub_route_menu(svc.get_agent_sources("vibey"))}
    assert menu["opaque-high"]["reasoning_efforts"] == ["low", "medium", "xhigh"]
    assert menu["opaque-low"]["reasoning_efforts"] == ["low", "medium", "high", "xhigh"]
    assert svc._invocation_resolution(cfg, "vibey", "fixture-family").source is None
    spare = replace(
        src,
        id="src_literal01",
        credential_ref="fixture-spare",
        kind="api_key",
        billing="metered",
        vendor="openai",
        models=[replace(src.models[0], id="fixture-family")],
    )
    cfg.sources.append(spare)
    agent.sources.order.append(spare.id)
    agent.models.append(ModelHubBackendModelConfig(id="fixture-family", origin="manual"))
    route = svc._invocation_resolution(cfg, "vibey", "fixture-family")
    assert (route.source.id, route.target_model) == (spare.id, "fixture-family")
    assert "family_id" not in svc.backend_catalog_models("vibey")[-1]
    agent.routes["fixture-family"] = ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(spare.id, "custom-exact"),))
    route = svc._invocation_resolution(cfg, "vibey", "fixture-family")
    assert (route.source.id, route.target_model) == (spare.id, "custom-exact")
    assert "family_efforts" not in svc.backend_catalog_models("vibey")[-1]


def test_same_family_different_credentials_never_unions(fixture):
    svc, src = fixture
    cfg = svc.store.load()
    agent = cfg.agents["vibey"]
    agent.models = []
    other = replace(
        src, id="src_other001", credential_ref="fixture-other", models=[replace(src.models[0], id="other-only")]
    )
    cfg.sources.append(other)
    agent.sources.order.append(other.id)
    record_listing(src, listing())
    record_listing(
        other,
        ModelInventory(
            [DiscoveredModel("other-only", family_id="fixture-family", family_level="other-level")],
            family_status="complete",
        ),
    )
    offers = {r["id"]: r["family_efforts"] for r in svc.agent_model_candidates("vibey")["providers"]}
    assert offers == {"opaque-high": ["low", "medium", "high", "xhigh"], "other-only": ["other-level"]}
    agent.models = [ModelHubBackendModelConfig(id=mid, origin="provider") for mid in offers]
    assert {r["id"]: r["family_efforts"] for r in svc.backend_catalog_models("vibey")} == offers
