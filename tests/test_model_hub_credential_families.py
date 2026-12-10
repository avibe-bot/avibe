"""Credential declarations, not transport ID spelling, control these menus and actual attempts."""

from dataclasses import dataclass, replace

import pytest

from config.v2_config import ModelHubBackendModelConfig, ModelHubModelConfig
from core.handlers.model_hub.adapter import DiscoveredModel, RawOutcomeKind
from core.handlers.model_hub.families import evidence
from core.handlers.model_hub.request import ModelHubRequest
from core.handlers.model_hub.service import ModelHubError
from tests.test_model_hub_l3 import _canonicalize_fixed_test_routes, _outcome, _service, _source


@dataclass(frozen=True)
class Row(DiscoveredModel):
    family_id: str | None = None
    family_level: str | None = None
    family_default: bool = False
    tier_roles: tuple[str, ...] = ()


class Listing(tuple):
    family_status = "complete"


def setup(tmp_path):
    sources = [
        replace(
            _source(f"src_grouping{n}", "Gemini", vendor="gemini", protocol="openai_chat", model_id="opaque-a"),
            kind="subscription",
            billing="monthly",
        )
        for n in (1, 2)
    ]
    service = _service(tmp_path, sources=sources)
    _canonicalize_fixed_test_routes(service)
    service.models_dev_catalog = lambda: {}
    agent = service.store.load().agents["vibey"]
    agent.sources.order = [s.id for s in sources]
    agent.models = [ModelHubBackendModelConfig(id="opaque-a", origin="provider", reasoning_efforts=["wrong"])]
    return service, sources


@pytest.mark.asyncio
async def test_cold_family_menu_and_legacy_catalog_save(tmp_path, monkeypatch):
    service, sources = setup(tmp_path)
    # Only the first credential supplies these legacy IDs.
    service.store.load().agents["vibey"].sources.order = [sources[0].id]
    rows = Listing(
        [
            Row("opaque-a", family_id="gemini-family", family_level="low"),
            Row("opaque-b", family_id="gemini-family", family_level="high", tier_roles=("test",)),
        ]
    )

    async def listing(*args, **kwargs):
        return rows

    monkeypatch.setattr(service.adapter, "discover_models", listing, raising=False)
    await service.refresh_source(sources[0].id, force=True)
    baseline = service.store.load().to_payload()

    async def unexpected(*args, **kwargs):
        pytest.fail("cold picker started engine or discovery")

    monkeypatch.setattr(service.adapter, "discover_models", unexpected)
    monkeypatch.setattr(service.adapter, "ensure", unexpected, raising=False)
    result = (await service.read_sources())[0]
    assert [r["id"] for r in result["models"]] == ["gemini-family"]
    assert result["models"][0]["reasoning_efforts"] == ["low", "high"]
    agent = await service.read_agent_sources("vibey")
    catalog = agent["catalog_models"]
    assert [(r["id"], r["reasoning_efforts"]) for r in catalog] == [("gemini-family", ["low", "high"])]
    from vibe import api, cli
    from types import SimpleNamespace

    menu = api.route_menu_options("vibey", hub_agent_reader=lambda backend: agent)
    current = cli._agent_models_current(SimpleNamespace(model="opaque-a", reasoning_effort=None), menu)
    assert (current["model"], current["reasoning_effort"], current["valid"]) == ("gemini-family", "low", True)
    assert (
        cli._check_session_route(
            menu,
            backend="vibey",
            current={"model": "opaque-a"},
            model="gemini-family",
            reasoning_effort="low",
            speed=None,
            menu_command="",
            help_command="",
        )[0]
        == {}
    )
    assert [r["id"] for r in service.agent_model_candidates("vibey")["in_list"]] == ["gemini-family"]
    await service.set_agent_models("vibey", catalog, catalog)
    assert service.store.load().to_payload() == baseline


@pytest.mark.asyncio
async def test_turn_selects_on_exact_source_after_refresh_rotation_and_withdrawal(tmp_path, monkeypatch):
    service, sources = setup(tmp_path)
    first, second = (s.id for s in sources)
    family = "gemini-family"
    rows = {
        sources[0].credential_ref: Listing([Row("opaque-a", family_id=family, family_level="low")]),
        sources[1].credential_ref: Listing(
            [
                Row("opaque-a", family_id=family, family_level="high"),
                Row("only-on-two", family_id=family, family_level="low", family_default=True),
            ]
        ),
    }

    async def listing(vendor, protocol, url, ref, **kwargs):
        return rows[ref]

    monkeypatch.setattr(service.adapter, "discover_models", listing, raising=False)
    for s in sources:
        await service.refresh_source(s.id)

    async def attempt(mid, level, expected):
        before = len(service.adapter.invocations)
        request = ModelHubRequest({}, protocol="openai_chat", family_effort=level)
        if expected is None:
            with pytest.raises(ModelHubError):
                await service.resolve(backend="vibey", model_id=mid, request=request)
        else:
            service.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=expected[0]))
            await service.resolve(backend="vibey", model_id=mid, request=request)
        assert service.adapter.invocations[before:] == ([(*expected, "vibey")] if expected else [])

    await attempt(family, "low", (first, "opaque-a"))
    await attempt(family, "high", (second, "opaque-a"))
    await attempt(family, None, (second, "only-on-two"))
    await attempt(family, "medium", None)
    await attempt("opaque-a", None, (first, "opaque-a"))
    # Same handle, new generation: no old defaults and no invented selection.
    service.store.load().sources[1].credential_generation = "vp_" + "a" * 32
    await attempt(family, None, None)
    await attempt(family, "high", None)
    await attempt("opaque-a", None, (first, "opaque-a"))
    rows[sources[0].credential_ref] = Listing([Row("opaque-a")])
    with pytest.raises(ModelHubError) as withdrawal:
        await service.refresh_source(first)
    assert withdrawal.value.code == 'source_model_in_route_chain'
    await attempt(family, 'low', (first, 'opaque-a'))
    plan = withdrawal.value.data
    await service.refresh_source(first, force=True, confirmed_remove_hops=plan['would_remove_hops'],
                                 confirmed_interruptions=plan['would_interrupt'])
    assert [m["id"] for m in service.list_sources()[0]["models"]] == ["opaque-a"]
    await attempt(family, "low", None)


@pytest.mark.asyncio
async def test_first_candidate_is_not_legacy_or_latest_and_no_call_read(tmp_path, monkeypatch, capsys):
    service, sources = setup(tmp_path)
    source = sources[0]
    # The previously released config and unannotated listings need no optional state to load.
    observed = (Row("opaque-a"),)

    async def listing(*args, **kwargs):
        return observed

    monkeypatch.setattr(service.adapter, "discover_models", listing, raising=False)
    assert evidence(source) == {}
    await service.refresh_source(source.id)
    assert not evidence(source).get("first_candidate")

    class Unavailable(Listing):
        family_status = "unavailable"

    observed = Unavailable([Row("opaque-a", tier_roles=("subscription",))])
    await service.refresh_source(source.id)
    initial = evidence(source)["first_candidate"]
    assert initial["status"] == "unavailable"
    assert initial["models"][0]["tier_roles"] == ("subscription",)
    observed = Listing([])
    await service._refresh_listed_source_in_background(source.id)
    assert evidence(source)["latest"] == {"status": "complete", "models": []}
    assert evidence(source)["first_candidate"] == initial
    assert source.credential_ref not in str(evidence(source))
    # Disconnect before reading proof. The local read has no adapter or discovery path.
    from core.handlers.model_hub import families, service as hub

    monkeypatch.setattr(hub, "V2ModelHubConfigStore", lambda: service.store)

    def disconnected(*args, **kwargs):
        raise AssertionError("offline read attempted engine access")

    monkeypatch.setattr(service.adapter, "discover_models", disconnected)
    families.main()
    import json

    report = json.loads(capsys.readouterr().out)
    assert report[0]["first_candidate"]["status"] == "unavailable"
    assert report[0]["latest"] == {"status": "complete", "models": []}
    assert report[1]["latest"] is None


@pytest.mark.asyncio
async def test_add_then_gateway_attempt_uses_selected_member_even_without_wire_effort(tmp_path, monkeypatch):
    import aiohttp
    from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
    from modules.agents.model_hub import ModelHubRuntimeRouter

    service, sources = setup(tmp_path)
    source = sources[0]
    agent = service.store.load().agents["vibey"]
    agent.models = []
    agent.sources.order = [source.id]

    async def listing(*args, **kwargs):
        return Listing([Row("opaque-a", family_id="gemini-family", family_level="novel"),
                        Row("opaque-b", family_id="gemini-family", family_level="other")])

    monkeypatch.setattr(service.adapter, "discover_models", listing, raising=False)
    await service.refresh_source(source.id)
    (candidate,) = service.agent_model_candidates("vibey")["providers"]
    assert (candidate["id"], candidate["family_efforts"]) == ("gemini-family", ["novel", "other"])
    suppliers = [{k: s[k] for k in ("source_id", "model_id")} for s in candidate.pop("suppliers")]
    assert suppliers == [{"source_id": source.id, "model_id": mid} for mid in ("opaque-a", "opaque-b")]
    with pytest.raises(ModelHubError) as changed:
        await service.set_agent_models("vibey", [], [candidate], expected_suppliers={candidate['id']: suppliers[:1]})
    assert changed.value.code == 'candidate_suppliers_changed'
    await service.set_agent_models("vibey", [], [candidate], expected_suppliers={candidate['id']: suppliers})
    gateway = ModelHubTurnGateway(service)
    try:
        launch = await ModelHubRuntimeRouter(service=service, turn_gateway=gateway).resolve(
            "vibey", "gemini-family", process_scope="vibey:family-fixture", turn_id="turn-family", family_effort="novel"
        )
        assert launch.target_model == "opaque-a"
        service.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source.id))
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{launch.gateway_base_url}/v1/chat/completions",
                headers={"Authorization": f"Bearer {launch.gateway_token}", **launch.gateway_request_metadata},
                json={"model": launch.runtime_model, "messages": []},
            ) as response:
                await response.read()
        assert service.adapter.invocations == [(source.id, "opaque-a", "vibey")]
    finally:
        await gateway.close()
