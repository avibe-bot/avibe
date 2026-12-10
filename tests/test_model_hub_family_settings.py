"""Settings reads a grouped identity but writes and calls exact targets."""

import asyncio
from dataclasses import replace

import pytest

from config.v2_config import ModelHubRouteConfig, ModelHubRouteHopConfig
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.families import record_listing
from core.handlers.model_hub.service import ModelHubError
from tests.test_model_hub_credential_families import Listing, Row, setup
from tests.test_model_hub_family_transport import FAMILY
from tests.test_model_hub_l3 import _outcome


def settings(tmp_path, *, default=False):
    service, (source, _) = setup(tmp_path)
    agent = service.store.load().agents["vibey"]
    agent.sources.order = [source.id]
    source.models.append(replace(source.models[0], id="opaque-b"))
    record_listing(
        source,
        Listing(
            [
                Row("opaque-a", family_id=FAMILY, family_level="low"),
                Row("opaque-b", family_id=FAMILY, family_level="high", family_default=default),
            ]
        ),
    )
    service.requested_model_override = lambda _: "opaque-a"
    return service, source, agent


def test_chain_overview_and_inspection(tmp_path):
    service, source, _ = settings(tmp_path)
    overview = service.agent_chains("vibey")
    assert [r["model_id"] for r in overview] == [FAMILY]
    chain = service.agent_chain("vibey", FAMILY)
    assert chain == overview[0]
    assert [(h["source_id"], h["model_id"]) for h in chain["chain"]] == [
        (source.id, "opaque-a"),
        (source.id, "opaque-b"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("default", [True, False])
async def test_agent_test_uses_only_declared_default(tmp_path, default):
    service, source, _ = settings(tmp_path, default=default)
    service.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200))
    probe = service.probe_agent("vibey", FAMILY)
    if default:
        result = await asyncio.wait_for(probe, timeout=3)
        assert result["reachable"]
        assert service.adapter.invocations == [(source.id, "opaque-b", "vibey")]
    else:
        with pytest.raises(ModelHubError) as refused:
            await asyncio.wait_for(probe, timeout=3)
        assert refused.value.code == "probe_no_candidate"
        assert service.adapter.invocations == []


@pytest.mark.asyncio
async def test_rename_grouped_single_catalog_identity_keeps_manual_hop(tmp_path):
    service, source, agent = settings(tmp_path)
    from sqlalchemy import select

    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions
    from tests.test_model_selection_addresses import _add_session

    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        for sid, selected in [("old-exact", "opaque-a"), ("selected-family", FAMILY)]:
            _add_session(conn, sid, selected)
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(agent_backend="vibey"))
    hop = ModelHubRouteHopConfig(source.id, "opaque-a")
    agent.routes["opaque-a"] = ModelHubRouteConfig(hops=(hop,))
    baseline = service.backend_catalog_models("vibey")
    assert [r["id"] for r in baseline] == [FAMILY]
    await service.set_agent_models("vibey", baseline, [{**baseline[0], "id": "custom"}], renames={FAMILY: "custom"})
    saved = service.store.load().agents["vibey"]
    assert [r.id for r in saved.models] == ["custom"]
    assert saved.routes["custom"].hops == (hop,)
    assert "opaque-a" not in saved.routes
    assert saved.models[0].reasoning_efforts == ["wrong"]  # raw metadata, not the projected family levels
    with engine.connect() as conn:
        assert list(
            conn.scalars(
                select(agent_sessions.c.model).where(agent_sessions.c.id.in_(["old-exact", "selected-family"]))
            )
        ) == ["custom", "custom"]


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [False, True])
async def test_ambiguous_or_changed_family_cannot_move_an_exact_row(tmp_path, concurrent):
    service, source, agent = settings(tmp_path)
    if not concurrent:
        agent.models.append(replace(agent.models[0], id="opaque-b"))
    for row in agent.models:
        agent.routes[row.id] = ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(source.id, row.id),))
    baseline = (await service.read_agent_sources("vibey"))["catalog_models"]
    assert baseline[0].get("renameable", True) is concurrent
    if concurrent:
        agent.models[0].max_output_tokens = 321
    before = service.store.load().to_payload()
    with pytest.raises(ModelHubError) as refused:
        await service.set_agent_models("vibey", baseline, [{**baseline[0], "id": "custom"}], renames={FAMILY: "custom"})
    assert refused.value.code == "backend_model_conflict"
    assert service.store.load().to_payload() == before
