"""A relay family is a new menu choice, not a rename of an inventory member."""

from dataclasses import replace

from aiohttp import web
import pytest

from config.v2_config import ModelHubBackendModelConfig, ModelHubRouteConfig, ModelHubRouteHopConfig
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.request import ModelHubRequest
from tests.test_model_hub_l3 import _outcome, _service, _source
from core.handlers.model_hub.service import ModelHubError
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.vibey.models import registry_providers
from tests.test_model_hub_retry_lifecycle import loopback_engine
from tests.test_vibey_agent import _Harness, _TEXT_STREAMS, engine, session  # noqa: F401
from vibe.api import _hub_route_menu
from vibe.model_hub_runtime.state import system_secrets


BASE = "gemini-5-nova"
LEVELS = ["low", "medium", "high", "xhigh"]


def relay(*ids, sid="src_fixture01", protocol="google"):
    source = _source(sid, "Relay", protocol=protocol, vendor="gemini" if protocol == "google" else "openai")
    source.models = [replace(source.models[0], id=mid) for mid in ids]
    return source


@pytest.fixture
def hub(tmp_path, monkeypatch):
    def build(*sources, saved=()):
        service = _service(tmp_path, sources=list(sources))
        monkeypatch.setattr(service, "_models_dev_descriptions", lambda *a, **kw: {})
        monkeypatch.setattr(service, "_current_builtin_models", lambda *a: [])
        for backend in service.store.load().agents.values():
            backend.routes = {}
        agent = service.store.load().agents["vibey"]
        agent.sources.order = [s.id for s in sources]
        agent.models = [ModelHubBackendModelConfig(id=mid, origin="provider") for mid in saved]
        return service, agent

    return build


@pytest.mark.asyncio
async def test_future_family_add_save_and_literal_upgrade(hub):
    old = BASE + "-high"
    src = relay(*(f"{BASE}-{level}" for level in reversed(LEVELS)))
    svc, agent = hub(src, saved=[old])
    choices = svc.agent_model_candidates("vibey")
    (row,) = choices["providers"]
    assert (row["id"], row["family_id"], row["family_efforts"]) == (BASE, BASE, LEVELS)
    assert row["reasoning_efforts"] == LEVELS
    assert [s["model_id"] for s in row["suppliers"]] == [BASE + "-medium"]
    assert choices["in_list"][0]["id"] == old and "family_id" not in choices["in_list"][0]
    before = [m.to_payload() for m in agent.models]
    await svc.set_agent_models(
        "vibey", before, [*before, ModelHubBackendModelConfig(id=BASE, origin="provider").to_payload()],
        expected_suppliers={BASE: [{"source_id": src.id, "model_id": BASE + "-medium"}]},
    )
    assert svc.agent_model_candidates("vibey")["providers"] == []
    menu = {row["value"]: row for row in _hub_route_menu(svc.get_agent_sources("vibey"))}
    assert svc.backend_catalog_models("vibey")[1]["family_efforts"] == LEVELS
    assert menu[BASE]["reasoning_efforts"] == LEVELS
    assert old in menu and not menu[old]["reasoning_efforts"]
    agent = svc.store.load().agents["vibey"]
    assert not agent.routes and agent.models[0].to_payload() == before[0]
    for key, expected in [(BASE, BASE + "-xhigh"), (old, old), (BASE, old)]:
        svc.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200))
        await svc.resolve(backend="vibey", model_id=key, stream=True, request=ModelHubRequest(
            {"generationConfig": {"thinkingConfig": {"thinkingLevel": "xhigh"}}}, protocol="google",
        ))
        assert svc.adapter.invocations[-1][:2] == (src.id, expected)
        if key == old:
            agent.routes[BASE] = ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(src.id, old),))


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_suffix", ["-medium", ""])
async def test_manual_neon_family_dispatch(hub, saved_suffix):
    base = "gemini-4-neon"
    fixed = base + "-medium"
    direct = relay(base, sid="src_direct01")
    src = relay(*(f"{base}-{level}" for level in LEVELS), "other")
    svc, _ = hub(direct, src, saved=[base, fixed])
    hops = [{"source_id": src.id, "model_id": base + saved_suffix}]
    automatic = svc.agent_chain("vibey", base)
    assert automatic["relay_family_members"] == {src.id: [f"{base}-{level}" for level in LEVELS]}
    assert [hop["model_id"] for hop in automatic["chain"]] == [base, base]
    assert "relay_family_members" not in svc.agent_chain("vibey", fixed)
    preview = svc.preview_agent_chain("vibey", base, {"manual_override": {"hops": hops}})
    assert preview["current"] == hops[0]
    await svc.set_agent_chain("vibey", base, {"hops": hops})
    row = svc.backend_catalog_models("vibey")[0]
    if saved_suffix:
        assert "family_efforts" not in row
    else:
        assert row["family_efforts"] == LEVELS
        assert _hub_route_menu(svc.get_agent_sources("vibey"))[0]["reasoning_efforts"] == LEVELS
    for effort in ("xhigh", "low", "high", None):
        svc.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200))
        await svc.resolve(backend="vibey", model_id=base, stream=True, request=ModelHubRequest(
            {}, protocol="google", routing_effort=effort,
        ))
        expected = fixed if saved_suffix else base + "-" + (effort or "medium")
        assert svc.adapter.invocations[-1][:2] == (src.id, expected)
    assert svc.agent_chain("vibey", base)["manual_override"]["hops"] == hops
    svc.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200))
    probe = await svc.probe_agent("vibey", base)
    assert probe["model_id"] == fixed
    assert svc.adapter.invocations[-1][:2] == (src.id, fixed)
    for key, literal in ((fixed, fixed), (base, "other")):
        await svc.set_agent_chain("vibey", key, {"hops": [{"source_id": src.id, "model_id": literal}]})
        svc.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200))
        await svc.resolve(backend="vibey", model_id=key, stream=True, request=ModelHubRequest(
            {}, protocol="google", routing_effort="xhigh",
        ))
        assert svc.adapter.invocations[-1][:2] == (src.id, literal)
        row = next(r for r in svc.backend_catalog_models("vibey") if r["id"] == key)
        assert "family_efforts" not in row


@pytest.mark.asyncio
async def test_bare_and_fixed_hops_can_share_a_default_without_losing_intent(hub):
    src = relay("moon-medium", "moon-high", protocol="openai_chat")
    svc, _ = hub(src, saved=["moon"])
    hops = [{"source_id": src.id, "model_id": key} for key in ("moon", "moon-medium")]
    result = await svc.set_agent_chain("vibey", "moon", {"hops": hops})
    assert [item["model_id"] for item in result["chain"]["chain"]] == ["moon", "moon-medium"]
    assert result["chain"]["current"] == hops[0]
    assert svc.backend_catalog_models("vibey")[0]["family_efforts"] == ["medium", "high"]
    # A missing family effort skips only the dynamic hop, not the explicit fallback.
    svc.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200))
    await svc.resolve(backend="vibey", model_id="moon", request=ModelHubRequest(
        {"reasoning_effort": "low"}, protocol="openai_chat",
    ))
    assert svc.adapter.invocations[-1][:2] == (src.id, "moon-medium")


@pytest.mark.asyncio
async def test_selector_survives_inventory_changes_and_cooldown(hub):
    src = relay("moon-low", "moon-high", "moon", protocol="openai_chat")
    src.models[-1].retired = True
    svc, _ = hub(src, saved=["alias"])
    await svc.set_agent_chain("vibey", "alias", {"hops": [{"source_id": src.id, "model_id": "moon"}]})
    before = svc.store.load()
    assert not svc._invalidated_route_hops(before, src.id)
    after = svc._clone_config(before)
    after.sources[0].models.append(replace(src.models[0], id="moon-medium"))
    assert not svc._inventory_removed_hops(before, after)
    assert not svc._moves_supply(before, after, frozenset())
    gateway = ModelHubTurnGateway(svc)
    try:
        router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
        source = before.sources[0]
        source.models[-1].retired = False
        launch = await router.describe_vibey_request("alias", reasoning_effort="minimal")
        assert launch.target_model == "moon" and "minimal" in launch.reasoning_efforts
        source.state = replace(source.state, status="cooldown", retry_at="2026-07-29T12:00:30+00:00",
                               detail_key="models.source.cooldown.rate_limited")
        launch = await router.describe_vibey_request("alias", reasoning_effort="high")
        assert launch.target_model == "moon-high" and "high" in launch.reasoning_efforts
    finally:
        await gateway.close()


def test_only_live_distinct_exact_siblings_on_one_source(hub):
    ids = ["solo-low", "solo-HIGH", "solo-lite", "solo-mini", "solo-pro", "solo-preview", "solo-thinking",
           "solo-tiered", "solo-image", "solo-high-preview", "solo_high", "solo-maxx", "bare"]
    src = relay(*ids, "solo-medium")
    src.models[-1].retired = True
    other = relay("solo-high", sid="src_other001")
    svc, _ = hub(src, other)
    offers = svc.agent_model_candidates("vibey")["providers"]
    assert {row["id"] for row in offers} == {*ids, "solo-high"}
    assert all("family_id" not in row for row in offers)


@pytest.mark.parametrize(("ids", "default"), [
    (["moon-low", "moon-high"], "moon-high"),
    (["moon-max", "moon-minimal"], "moon-minimal"),
    (["moon-high", "moon", "moon-medium"], "moon"),
])
def test_default_echo_and_registered_subset(hub, ids, default):
    src = relay(*ids, protocol="openai_chat")
    svc, _ = hub(src)
    (offer,) = svc.agent_model_candidates("vibey")["providers"]
    assert (offer["id"], offer["suppliers"][0]["model_id"]) == ("moon", default)
    (single,) = svc.agent_model_candidates("vibey", registered={src.id: frozenset([ids[0]])})["providers"]
    assert single["id"] == ids[0] and "family_id" not in single
    assert {row["id"] for row in svc.agent_model_candidates("opencode")["providers"]} == set(ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True])
async def test_each_source_keeps_its_own_levels_and_only_matching_hops_run(hub, manual):
    first = relay("moon-medium", "moon-low", protocol="openai_chat")
    second = relay("moon-high", "moon-xhigh", sid="src_other001", protocol="openai_chat")
    svc, _ = hub(first, second, saved=["moon"])
    (row,) = svc.agent_model_candidates("vibey")["in_list"]
    assert row["family_efforts"] == ["low", "medium"]
    assert [s["model_id"] for s in row["suppliers"]] == ["moon-medium", "moon-high"]
    if manual:
        await svc.set_agent_chain("vibey", "moon", {"hops": [
            {"source_id": src.id, "model_id": "moon"} for src in (first, second)
        ]})
    svc.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200))
    resolved = await svc.resolve(backend="vibey", model_id="moon", request=ModelHubRequest(
        {"reasoning_effort": "high"}, protocol="openai_chat",
    ))
    assert [(s, m) for s, m, _ in svc.adapter.invocations] == [(second.id, "moon-high")]
    # After output, a healthy default-only hop is still not a backup for high.
    failure = _outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error",
                       source_id=second.id, stream_started=True)
    settled = await svc.settle_handle_outcome(
        resolved, failure, termination_origin="upstream_terminal", record_attempt=lambda *args: None,
    )
    assert settled.turn_outcome.source_transition_persisted is True
    assert settled.turn_outcome.next_current_changed is False
    affected = svc.store.load().sources[1]
    assert set(affected.model_states) == {"moon-high"}
    assert affected.state_for("moon-high").status == "cooldown"
    assert affected.state_for("moon-xhigh").status == "standby"


@pytest.mark.asyncio
async def test_official_bare_unchanged_and_fallback_uses_exact_member(hub):
    src = relay("nova", protocol="openai_chat")
    split = relay("nova", "nova-low", "nova-high", sid="src_other001", protocol="openai_chat")
    svc, _ = hub(src, split, saved=["nova"])
    assert "family_id" not in svc.backend_catalog_models("vibey")[0]
    svc.adapter.outcomes.extend([_outcome(RawOutcomeKind.HTTP_ERROR, status=503),
                                 _outcome(RawOutcomeKind.SUCCESS, status=200)])
    await svc.resolve(backend="vibey", model_id="nova", request=ModelHubRequest(
        {"reasoning_effort": "low"}, protocol="openai_chat",
    ))
    assert [(s, m) for s, m, _ in svc.adapter.invocations] == [(src.id, "nova"), (split.id, "nova-low")]
    assert [request["reasoning_effort"] for request in svc.adapter.requests] == ["low", "low"]


@pytest.mark.asyncio
async def test_preview_and_launch_check_the_selected_tier_not_a_healthy_default(hub):
    svc, _ = hub(relay("moon-low", "moon-high", protocol="openai_chat"), saved=["moon"])
    gateway = ModelHubTurnGateway(svc)
    try:
        router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
        preview = await router.describe_vibey_request("moon", reasoning_effort="low")
        assert preview.target_model == "moon-low"
        with pytest.raises(ModelHubError) as error:
            await router.resolve("vibey", "moon", reasoning_effort="xhigh")
        assert error.value.supply_state == "interrupted"
    finally:
        await gateway.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["codex", "claude"])
async def test_native_backend_launch_resolves_effort_before_normalizing_and_preserves_handle(hub, backend):
    first = relay("moon-medium", "moon-low", protocol="openai_chat")
    second = relay("moon-high", "moon-xhigh", sid="src_other001", protocol="openai_chat")
    svc, _ = hub(first, second)
    agent = svc.store.load().agents[backend]
    agent.models = [ModelHubBackendModelConfig(id="moon", origin="provider")]
    agent.sources.order = [first.id, second.id]
    gateway = ModelHubTurnGateway(svc)
    try:
        router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
        launch = await router.resolve(backend, "moon", reasoning_effort="high", process_scope="test", turn_id="turn_one")
        assert (launch.source_id, launch.target_model, launch.reasoning_efforts) == (second.id, "moon-high", ("high", "xhigh"))
        route = gateway.correlation.prepared_gateway_route(
            backend=backend, token=launch.gateway_token, request_metadata=launch.gateway_request_metadata,
        )
        assert route.resolved_model_id == "moon-high"
        assert route.routing_effort == ("high" if backend == "claude" else None)
    finally:
        await gateway.close()


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.asyncio
@pytest.mark.parametrize(("protocol", "effort"), [
    ("google", "xhigh"), ("openai_chat", "xhigh"), ("openai_responses", "xhigh"), ("openai_chat", "minimal"),
])
async def test_vibey_launch_and_gateway_keep_selection_before_wire_normalization(
    hub, tmp_path, monkeypatch, engine, session, protocol, effort,
):
    monkeypatch.setattr(system_secrets, "live_sealing_enabled", lambda: False)
    src = relay(*(f"{BASE}-{level}" for level in LEVELS), protocol=protocol)
    if effort == "minimal":
        src.models.append(replace(src.models[0], id=BASE))
    svc, agent = hub(src, saved=[BASE])
    if protocol == "google":
        agent.routes[BASE] = ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(src.id, BASE),))
    captured = []

    async def respond(request):
        captured.append((request.path, await request.json()))
        if protocol == "openai_responses":
            # Unlike the direct renderer fixture, the engine requires named SSE events.
            from tests.test_model_hub_streamed_overload import ending, event

            body = event({"type": "response.output_item.added", "output_index": 0, "item": {"type": "message", "id": "msg_1"}})
            body += event({"type": "response.output_text.delta", "output_index": 0, "delta": "hi"})
            return web.Response(body=body + ending(), content_type="text/event-stream")
        return web.Response(text=_TEXT_STREAMS[protocol][1], content_type="text/event-stream")

    gateway = ModelHubTurnGateway(svc)
    try:
        async with loopback_engine(tmp_path, svc, respond) as (adapter, _):
            prefix = await adapter.credential_address(svc.store.load().sources[0].credential_ref)
            harness = _Harness(engine, tmp_path, "avibe", [], session_id=session, providers=registry_providers(media_loader=None))
            harness.controller.model_hub_runtime = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
            request = harness.request("hello")
            request.vibe_agent_model = BASE
            request.vibe_agent_reasoning_effort = effort
            await harness.agent.handle_message(request)
            assert captured, harness.controller.terminals
            [(path, body)] = captured
            if protocol == "google":
                # The selection, not the wire level, picks the relay member; an unmeasured Gemini sends the level
                # its hop declares, so the body agrees with the member it reaches.
                assert path.endswith(f"/{BASE}-xhigh:streamGenerateContent")
                assert body["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "xhigh"
            else:
                target = BASE if effort == "minimal" else BASE + "-xhigh"
                assert body["model"] == f"{prefix}/{target}"
                assert (body["reasoning_effort"] if protocol == "openai_chat" else body["reasoning"]["effort"]) == effort
    finally:
        await gateway.close()
