"""Exercise the identities at discovery, edit, and evidence boundaries."""

import pytest

from config.v2_config import V2Config, ModelHubBackendModelConfig
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.capability_evidence import EvidenceFeature
from core.handlers.model_hub.families import _load, accepted_listing, record_listing
from core.handlers.model_hub.request import ModelHubRequest
from core.handlers.model_hub.service import ModelHubError, V2ModelHubConfigStore, source_identity
from storage.sessions_service import SQLiteSessionsService
from tests.test_model_hub_family_transport import FAMILY, Row, Listing, fixture
from tests.test_model_hub_hosted_tools_config import _refuse
from tests.test_model_hub_l3 import _outcome


def config(tmp_path):
    service, source, _ = fixture(tmp_path, False)
    cfg = service.store.load()
    for backend in cfg.agents.values():
        backend.routes.clear()
    agent = cfg.agents["codex"]
    agent.mode = "hub"
    agent.sources.order = [source.id]
    agent.models = [ModelHubBackendModelConfig(id="opaque-a", origin="provider")]
    source.models = source.models[:1]
    record_listing(source, Listing([Row("opaque-a", family_id=FAMILY, family_level="low")]))
    return service, source


async def send(service, model, level):
    request = ModelHubRequest(
        {"input": "hello", "reasoning": {"effort": level}}, protocol="openai_responses", family_effort=level
    )
    service.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200))
    try:
        await service.resolve_with_recovery(backend="codex", model_id=model, request=request, stream=False)
    except ModelHubError as exc:
        return exc.code
    return service.adapter.invocations[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
async def test_same_member_changed_level_preserves_cold_session(tmp_path, monkeypatch, background):
    service, source = config(tmp_path)
    v2 = V2Config.default()
    cfg = service.store.load()
    cfg.from_payload(cfg.to_payload())
    v2.model_hub = cfg
    v2.save()
    service.store = V2ModelHubConfigStore()
    db = tmp_path / "saved.sqlite"
    sessions = SQLiteSessionsService(db)
    try:
        sid = sessions.reserve_agent_session(
            scope_key="avibe::project::fixture",
            agent_backend="codex",
            session_anchor="level-test",
            model=FAMILY,
            reasoning_effort="low",
            workdir=str(tmp_path),
        )
    finally:
        sessions.close()
    hop = (source.id, "opaque-a", "codex")
    assert await send(service, FAMILY, "low") == hop
    service.adapter.invocations.clear()

    async def discover(*a, **kw):
        return Listing([Row("opaque-a", family_id=FAMILY, family_level="high")])

    monkeypatch.setattr(service.adapter, "discover_models", discover, raising=False)
    plan = None
    if background:
        service._stale_listings[source.id] = {source_identity(source): frozenset({"opaque-a"})}
        await service._refresh_listed_source_in_background(source.id)
    else:
        try:
            await service.refresh_source(source.id)
        except ModelHubError as exc:
            plan = exc.data
    service.store = V2ModelHubConfigStore()
    _load.cache_clear()
    current = next(s for s in service.store.load().sources if s.id == source.id)
    accepted = [(m["id"], m["family_level"]) for m in accepted_listing(current)["models"]]
    sessions = SQLiteSessionsService(db)
    try:
        row = sessions.get_agent_session_by_id(sid)
        selection = (row["model"], row["reasoning_effort"])
    finally:
        sessions.close()
    dispatch = await send(service, *selection)
    observed = (bool(plan), accepted, selection, dispatch, service.adapter.invocations)
    if plan:
        assert any(h["menu_model"] == FAMILY and h.get("family_effort") == "low" for h in plan["would_remove_hops"])
    assert observed == (not background, [("opaque-a", "low")], (FAMILY, "low"), hop, [hop])
    if not background:
        await service.refresh_source(
            source.id,
            force=True,
            confirmed_remove_hops=plan["would_remove_hops"],
            confirmed_interruptions=plan["would_interrupt"],
        )
        assert await send(service, *selection) == "effort_unsupported"
        assert await send(service, FAMILY, "high") == hop


@pytest.mark.asyncio
async def test_grouped_only_route_override_refusal_is_nonmutating(tmp_path):
    """Post-RC: never persist an override under an identity absent from the stored menu."""
    service, source, other = fixture(tmp_path, False)
    agent = service.store.load().agents["vibey"]
    agent.models = [ModelHubBackendModelConfig(id="opaque-a", origin="provider")]
    assert FAMILY in {m["id"] for m in service.backend_catalog_models("vibey")}
    route = {"hops": [{"source_id": other.id, "model_id": "other"}, {"source_id": source.id, "model_id": "opaque-a"}]}
    before = service.store.load().to_payload()

    def result(response):
        return [(r["source_id"], r["model_id"]) for r in response["chain"]]

    try:
        preview = result(service.preview_agent_chain("vibey", FAMILY, {"manual_override": route}))
    except ModelHubError as exc:
        preview = exc.code
    try:
        saved = result((await service.set_agent_chain("vibey", FAMILY, route))["chain"])
    except ModelHubError as exc:
        saved = exc.code
    assert (preview, saved) == ("mapping_target_unavailable", "mapping_target_unavailable")
    assert service.store.load().to_payload() == before


@pytest.mark.asyncio
async def test_grouped_source_exposes_effective_member_refusal(tmp_path):
    service, source = config(tmp_path)
    feature = EvidenceFeature.effort("low")
    _refuse(service, source, "opaque-a", feature)
    assert service.hosted_evidence().unsupported(source, "opaque-a", feature)
    assert await send(service, FAMILY, "low") == "effort_unsupported"
    assert not service.adapter.invocations
    data = next(s for s in await service.read_sources() if s["id"] == source.id)
    exact = [(m["id"], [e["effort"] for e in m.get("refused_efforts", [])]) for m in data["test_models"]]
    assert data["models"][0]["member_ids"] == ["opaque-a"]
    assert exact == [("opaque-a", ["low"])]
    await service.clear_source_evidence(source.id, {"model_id": FAMILY, "feature": feature.payload()})
    assert await send(service, FAMILY, "low") == "effort_unsupported"
    assert not service.adapter.invocations
    await service.clear_source_evidence(source.id, {"model_id": "opaque-a", "feature": feature.payload()})
    assert await send(service, FAMILY, "low") == (source.id, "opaque-a", "codex")
