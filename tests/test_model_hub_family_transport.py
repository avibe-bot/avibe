"""Every family consumer must inspect the same ordered transport addresses."""

import json
from dataclasses import replace
from types import SimpleNamespace

import aiohttp
import pytest

from config.v2_config import ModelHubBackendModelConfig, ModelHubRouteConfig, ModelHubRouteHopConfig as Hop
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.families import record_listing
from core.handlers.model_hub.service import ModelHubError
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.test_model_hub_credential_families import setup, Listing, Row
from tests.test_model_hub_l3 import _outcome

FAMILY = "gemini-family"


def fixture(tmp_path, literal=True):
    service, sources = setup(tmp_path)
    cfg = service.store.load()
    sub, spare = cfg.sources
    sub.models.append(replace(sub.models[0], id="opaque-hidden"))
    record_listing(
        sub,
        Listing(
            [
                Row("opaque-a", family_id=FAMILY, family_level="low", selectable="yes"),
                Row("opaque-hidden", family_id=FAMILY, family_level="debug", selectable="no"),
            ]
        ),
    )
    spare.kind = "api_key"
    spare.billing = "metered"
    spare.vendor = "openai"
    spare.models[0].id = FAMILY if literal else "other"
    cfg.agents["vibey"].models = [ModelHubBackendModelConfig(id=FAMILY, origin="provider")]
    return service, sub, spare


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", ["pinned-member", "custom-api", "literal", "unlisted-override"])
async def test_launch_preserves_pinned_pairs_and_literal_supplier(tmp_path, manual):
    service, sub, spare = fixture(tmp_path)
    cfg = service.store.load()
    agent = cfg.agents["vibey"]
    target = FAMILY
    expected = spare
    if manual != "literal":
        expected = sub if manual == "pinned-member" else spare
        target = "opaque-hidden" if expected is sub else "custom-target"
        agent.routes[FAMILY] = ModelHubRouteConfig(hops=(Hop(expected.id, target),))
        if manual == "unlisted-override":
            agent.models = []
            agent.sources.order = [sub.id]
    gateway = ModelHubTurnGateway(service)
    try:
        launch = await ModelHubRuntimeRouter(service=service, turn_gateway=gateway).resolve(
            "vibey", FAMILY, family_effort="high"
        )
        assert (launch.source_id, launch.target_model) == (expected.id, target)
    finally:
        await gateway.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unsupported", "unlisted", "blocked"])
async def test_real_preflight_classifies_the_family_not_its_label(tmp_path, case):
    service, sub, _ = fixture(tmp_path, False)
    agent = service.store.load().agents["vibey"]
    if case == "unlisted":
        agent.models = []
    if case == "blocked":
        sub.state.status = "needs_action"
        sub.state.detail_key = "models.source.needs_action.oauth_expired"
    gateway = ModelHubTurnGateway(service)
    try:
        from modules.agents.vibey.agent import VibeyAgent

        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        context = SimpleNamespace(platform_specific={})
        request = SimpleNamespace(
            subagent_model=FAMILY,
            vibe_agent_model=None,
            context=context,
            subagent_reasoning_effort="low" if case == "blocked" else "high",
            vibe_agent_reasoning_effort=None,
        )
        turn = SimpleNamespace(request=request, session_id="family-test", turn_id="turn-family-test")
        launcher = SimpleNamespace(controller=SimpleNamespace(model_hub_runtime=router))
        with pytest.raises(ModelHubError) as caught:
            await VibeyAgent._preflight(launcher, turn)
        err = caught.value
        if case == "unsupported":
            assert (err.code, err.status) == ("effort_unsupported", 422)
        elif case == "unlisted":
            assert err.code == "mapping_target_unavailable"
        else:
            assert any((b.source_id, b.model_id) == (sub.id, "opaque-a") for b in err.blockers)
        assert not service.adapter.invocations
    finally:
        await gateway.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", [False, True])
async def test_gateway_fails_over_by_transport_pair_after_launch(tmp_path, switch):
    service, sub, spare = fixture(tmp_path)
    gateway = ModelHubTurnGateway(service)
    try:
        backend = "codex" if switch else "vibey"
        cfg = service.store.load()
        if switch:
            agent = cfg.agents[backend]
            agent.mode = "hub"
            agent.models.append(ModelHubBackendModelConfig(id=FAMILY, origin="provider"))
            agent.sources.order = [sub.id, spare.id]
        launch = await ModelHubRuntimeRouter(service=service, turn_gateway=gateway).resolve(
            backend, FAMILY, family_effort="low", process_scope=backend + ":family-test", turn_id="turn-family-test"
        )
        if switch:
            cfg.agents[backend].mode = "direct"
        service.adapter.outcomes.extend(
            [
                _outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_exceeded"),
                _outcome(RawOutcomeKind.SUCCESS, status=200),
            ]
        )
        async with aiohttp.ClientSession() as client:
            headers = {"Authorization": "Bearer " + launch.gateway_token}
            if switch:
                assert launch.gateway_request_metadata
                headers["x-codex-turn-metadata"] = json.dumps(launch.gateway_request_metadata)
            else:
                headers.update(launch.gateway_request_metadata)
            async with client.post(
                launch.gateway_base_url + ("/v1/responses" if switch else "/v1/chat/completions"),
                headers=headers,
                json={"model": launch.runtime_model, **({"input": "ping"} if switch else {"messages": []})},
            ) as res:
                body = await res.read()
        assert res.status == 200, body
        assert service.adapter.invocations == [(sub.id, "opaque-a", backend), (spare.id, FAMILY, backend)], (
            res.status,
            body,
        )
    finally:
        await gateway.close()


def test_supplier_echo_contains_literal_and_no_hidden_member(tmp_path):
    service, sub, spare = fixture(tmp_path)
    row = next(r for r in service.agent_model_candidates("vibey")["in_list"] if r["id"] == FAMILY)
    assert [(r["source_id"], r["model_id"]) for r in row["suppliers"]] == [(sub.id, "opaque-a"), (spare.id, FAMILY)]


@pytest.mark.asyncio
async def test_mixed_supplier_echo_validates_pairs_on_save(tmp_path):
    service, sub, spare = fixture(tmp_path)
    agent = service.store.load().agents["vibey"]
    agent.models = []
    row = next(r for r in service.agent_model_candidates("vibey")["providers"] if r["id"] == FAMILY)
    echo = [{k: hop[k] for k in ("source_id", "model_id")} for hop in row["suppliers"]]
    assert echo == [{"source_id": sub.id, "model_id": "opaque-a"}, {"source_id": spare.id, "model_id": FAMILY}]
    desired = [ModelHubBackendModelConfig(id=FAMILY, origin="provider").to_payload()]
    with pytest.raises(ModelHubError) as stale:
        await service.set_agent_models("vibey", [], desired, expected_suppliers={FAMILY: echo[:-1]})
    assert stale.value.code == "candidate_suppliers_changed" and not agent.models
    await service.set_agent_models("vibey", [], desired, expected_suppliers={FAMILY: echo})
    assert [r.id for r in service.store.load().agents["vibey"].models] == [FAMILY]


def test_mutation_guard_tracks_exact_members_of_saved_family(tmp_path):
    service, sub, _ = fixture(tmp_path, False)
    refs = service._effective_hop_refs(service.store.load(), backend="vibey")
    assert any(r["menu_model"] == FAMILY and (r["source_id"], r["model_id"]) == (sub.id, "opaque-a") for r in refs)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked,target", [(True, "custom-x"), (False, "opaque-hidden"), (False, "opaque-a")])
async def test_saved_mapping_inspects_transport_in_picker_and_preflight(tmp_path, blocked, target):
    service, sub, spare = fixture(tmp_path)
    cfg = service.store.load()
    agent = cfg.agents["vibey"]
    owner = spare if blocked else sub
    agent.models = [ModelHubBackendModelConfig(id="opaque-a", origin="provider")]
    agent.routes["opaque-a"] = ModelHubRouteConfig(hops=(Hop(owner.id, target),))
    if blocked:
        owner.state.status = "needs_action"
        owner.state.detail_key = "models.source.needs_action.oauth_expired"
    service.requested_model_override = lambda _: "opaque-a"
    service.named_agents_override = lambda _: [("saved", "opaque-a")]
    payload = await service.read_agent_sources("vibey")
    visible = payload["selected_model_id"]
    assert visible == ("opaque-a" if blocked or target == "opaque-hidden" else FAMILY)
    assert payload["named_agents"][0]["effective_model_id"] == visible
    assert payload["model_supply"] == [
        {"model_id": visible, "chain_length": 1, "route_origin": "manual", "has_runnable_hop": not blocked}
    ]
    if not blocked:
        assert next(row for row in service.backend_catalog_models("vibey") if row["id"] == visible)["routeable"]
    gateway = ModelHubTurnGateway(service)
    try:
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        if blocked:
            with pytest.raises(ModelHubError) as err:
                await router.resolve("vibey", "opaque-a")
            assert [(b.source_id, b.model_id) for b in err.value.blockers] == [(owner.id, target)]
        else:
            launch = await router.resolve("vibey", "opaque-a")
            assert (launch.source_id, launch.target_model) == (owner.id, target)
    finally:
        await gateway.close()


@pytest.mark.asyncio
async def test_deleting_only_family_supplier_requires_confirmation(tmp_path):
    service, sub, _ = fixture(tmp_path, False)
    with pytest.raises(ModelHubError) as err:
        await service.delete_source(sub.id)
    assert err.value.code == "source_in_route_chain"
    assert any(
        row["menu_model"] == FAMILY and row["model_id"] == "opaque-a" for row in err.value.data["would_remove_hops"]
    )
