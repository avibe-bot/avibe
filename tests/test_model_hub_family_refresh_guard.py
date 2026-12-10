"""Guard discovery proposals without turning a new observation into a saved route."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from config.v2_config import ModelHubRouteConfig, ModelHubRouteHopConfig as Hop
from core.handlers.model_hub.families import FamilyMenu, evidence, record_listing
from core.handlers.model_hub.service import ModelHubError
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.test_model_hub_credential_families import Listing, Row, setup
from tests.test_model_hub_family_transport import FAMILY, fixture


def test_manual_only_source_cannot_vote_on_automatic_picker(tmp_path):
    service, (auto, custom) = setup(tmp_path)
    agent = service.store.load().agents["vibey"]
    agent.sources.order = [auto.id]
    agent.routes["other"] = ModelHubRouteConfig(hops=(Hop(custom.id, "opaque-a"),))
    auto.models.append(replace(auto.models[0], id="low-member"))
    record_listing(
        auto, Listing([Row("opaque-a", selectable="no"), Row("low-member", family_id=FAMILY, family_level="low")])
    )
    record_listing(custom, Listing([Row("opaque-a", family_id=FAMILY, family_level="high", selectable="unknown")]))
    menu = FamilyMenu(service.store.load(), "vibey")
    assert menu.levels[FAMILY] == ["low"] and "opaque-a" in menu.hidden
    assert "opaque-a" not in menu.aliases and custom.id not in menu.registered
    assert menu.inspect("other").target_model == "opaque-a"


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("retain_raw", [False, True])
async def test_declined_refresh_keeps_route_after_cold_read(tmp_path, monkeypatch, background, retain_raw):
    from core.handlers.model_hub.families import _load

    service, sub, _ = fixture(tmp_path, False)
    agent = service.store.load().agents["vibey"]
    agent.sources.order = [sub.id]
    proposed = Listing([Row(m.id) for m in sub.models] if retain_raw else [])

    async def discover(*args, **kwargs):
        return proposed

    monkeypatch.setattr(service.adapter, "discover_models", discover, raising=False)
    before = service.store.load().to_payload()
    if background:
        from core.handlers.model_hub.service import source_identity

        service._stale_listings[sub.id] = {source_identity(sub): frozenset({"opaque-a"})}
        await service._refresh_listed_source_in_background(sub.id)
    else:
        with pytest.raises(ModelHubError) as refused:
            await service.refresh_source(sub.id)
        assert refused.value.code in ("source_model_in_route_chain", "source_last_supplier")
    _load.cache_clear()
    assert service.store.load().to_payload() == before
    assert [m["id"] for m in evidence(sub)["latest"]["models"]] == [m.id for m in proposed]
    gateway = ModelHubTurnGateway(service)
    try:
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        launch = await router.resolve("vibey", FAMILY, family_effort="low")
        assert (launch.source_id, launch.target_model) == (sub.id, "opaque-a")
        if not background:
            plan = refused.value.data
            await service.refresh_source(
                sub.id,
                force=True,
                confirmed_remove_hops=plan["would_remove_hops"],
                confirmed_interruptions=plan["would_interrupt"],
            )
            with pytest.raises(ModelHubError):
                await router.resolve("vibey", FAMILY, family_effort="low")
    finally:
        await gateway.close()


@pytest.mark.asyncio
async def test_stale_grouped_catalog_edit_preserves_the_other_writer(tmp_path):
    service, (source, _) = setup(tmp_path)
    cfg = service.store.load()
    agent = cfg.agents["vibey"]
    agent.sources.order = [source.id]
    agent.models[0].max_output_tokens = 100
    record_listing(source, Listing([Row("opaque-a", family_id=FAMILY, family_level="low")]))
    baseline = service.backend_catalog_models("vibey")
    assert baseline[0]["id"] == FAMILY
    await service.set_agent_models("vibey", baseline, [{**baseline[0], "max_output_tokens": 200}])
    with pytest.raises(ModelHubError) as refused:
        await service.set_agent_models("vibey", baseline, [{**baseline[0], "max_output_tokens": 300}])
    assert (refused.value.status, refused.value.code) == (409, "backend_model_conflict")
    assert service.store.load().agents["vibey"].models[0].max_output_tokens == 200


@pytest.mark.asyncio
async def test_grouped_source_exposes_transport_rows_for_probes(tmp_path):
    service, source, _ = fixture(tmp_path, False)
    payload = next(row for row in await service.read_sources() if row["id"] == source.id)
    assert [row["id"] for row in payload["models"]] == [FAMILY]
    assert [row["id"] for row in payload["test_models"]] == ["opaque-a", "opaque-hidden"]
    assert "test_models" not in service.store.load().to_payload()["sources"][0]


@pytest.mark.asyncio
async def test_missing_opencode_overlay_launch_explains_blocked_family(tmp_path):
    service, sub, _ = fixture(tmp_path, False)
    cfg = service.store.load()
    agent = cfg.agents["opencode"]
    agent.models = list(cfg.agents["vibey"].models)
    agent.sources.order = [sub.id]
    sub.state.status = "needs_action"
    sub.state.detail_key = "models.source.needs_action.oauth_expired"
    router = ModelHubRuntimeRouter(service=service)
    with pytest.raises(ModelHubError) as err:
        await router.resolve_opencode_overlay_launch(SimpleNamespace(launches=()), FAMILY, config=cfg)
    assert (sub.id, "opaque-a") in [(b.source_id, b.model_id) for b in err.value.blockers]
