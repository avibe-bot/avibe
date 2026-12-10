"""A v8 picker decision is independent of family completeness and never revokes a route."""

import pytest

from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.families import evidence
from tests.test_model_hub_credential_families import setup
from tests.test_model_hub_l3 import _outcome
from vibe.model_hub_runtime.adapter import _discovered_models


@pytest.mark.asyncio
async def test_no_is_per_credential_persisted_and_exact_route_still_sends(tmp_path, monkeypatch):
    service, sources = setup(tmp_path)

    def payload(value):
        return {"model_family_status": "unavailable", "models": [{"id": "opaque-a", "selectable": value}]}

    answers = {sources[0].credential_ref: "no", sources[1].credential_ref: "unknown"}

    async def discover(_vendor, _protocol, _url, ref, **_):
        return _discovered_models(payload(answers[ref]), declared_families=True)

    monkeypatch.setattr(service.adapter, "discover_models", discover, raising=False)
    for source in sources:
        await service.refresh_source(source.id)
    assert evidence(sources[0])["first_candidate"]["models"][0]["selectable"] == "no"
    assert evidence(sources[1])["latest"]["models"][0]["selectable"] == "unknown"

    def offers():
        return [m["id"] for m in service.agent_model_candidates("vibey")["in_list"]]

    assert "opaque-a" in offers()
    answers[sources[1].credential_ref] = "no"
    await service.refresh_source(sources[1].id)
    assert "opaque-a" not in offers()
    service.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS))
    assert (await service.resolve(backend="vibey", model_id="opaque-a", request={})).model_id == "opaque-a"
    agent = service.store.load().agents["vibey"]
    agent.models[0].origin = "manual"
    assert "opaque-a" in offers()


def test_raw_unregistered_link_does_not_join_after_prefix_removal():
    data = {
        "models": [{"id": "p/raw", "selectable": "yes"}],
        "model_family_status": "complete",
        "model_families": [{"id": "p/group", "members": [{"id": "raw", "level": "low"}]}],
    }
    listing = _discovered_models(data, "p", declared_families=True)
    assert listing.family_status == "unavailable" and listing[0].family_id is None
    assert listing[0].selectable == "yes"
