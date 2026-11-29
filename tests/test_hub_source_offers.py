"""Hub offers: a saved order ranks present rows; it never supplies a model."""
import asyncio
import json
from copy import deepcopy

import pytest

from core.handlers.model_hub.service import ModelHubError

from config.v2_config import ModelHubBackendModelConfig, ModelHubConfig
from core.handlers.model_hub.resolver import effective_model_route
from tests.test_model_hub_api import _service, _set_claude_route_fixture


@pytest.fixture(params=['claude', 'codex'])
def offered(tmp_path, monkeypatch, request):
    service, store, _ = _service(tmp_path)
    backend = request.param
    vendor = 'anthropic' if backend == 'claude' else 'openai'
    mid = 'claude-opus-9-9' if backend == 'claude' else 'gpt-9.9'
    a, b = "src_aaaaaaaa", "src_bbbbbbbb"
    _set_claude_route_fixture(store, (a, b), mid)
    store.config.agents['claude'].routes.clear()
    agent = store.config.agents[backend]
    agent.sources.order = [a, b]
    for source in store.config.sources:
        source.vendor = vendor
        source.protocol = 'anthropic' if backend == 'claude' else 'openai_responses'
    agent.models = [ModelHubBackendModelConfig(id="manual-row")]
    store.requested_models[backend] = mid
    metadata = dict(provider_id=vendor, first_party=True, match_kind="exact", display_name=mid,
                    models_dev_id=f"{vendor}/{mid}", context_window=123456, max_output_tokens=8192,
                    input_modalities=["text"], output_modalities=["text"], supports_tools=True,
                    supports_reasoning=False, reasoning_efforts=[])

    def describe(ids, *, fetch_catalog=True):
        assert not fetch_catalog
        return {mid: metadata} if mid in ids else {}

    monkeypatch.setattr(service, "_models_dev_descriptions", describe)
    monkeypatch.setattr(service, "_withdrawn_builtin_model_ids", lambda backend: set())

    def menu():
        return service.backend_catalog_models(backend)

    def hops():
        view = service.project_offer_menu(store.load(), backend)
        return [hop.source_id for hop in effective_model_route(view, backend, mid).hops]

    return service, store, backend, mid, a, b, menu, hops


def test_rank_and_saved_id_survive_withdrawal_without_membership(offered):
    service, store, backend, mid, a, b, menu, hops = offered
    baseline = menu()
    assert [row["id"] for row in baseline] == ["manual-row", mid]
    assert hops() == [a, b]
    assert not store.config.agents[backend].model_order
    asyncio.run(service.set_agent_models(backend, baseline, list(reversed(baseline))))
    store.config = ModelHubConfig.from_payload(store.config.to_payload())
    assert [row.id for row in store.config.agents[backend].models] == ["manual-row"]
    assert [row["id"] for row in menu()] == [mid, "manual-row"]
    original = store.config.sources[0].models
    store.config.sources[0].models = []
    assert hops() == [b]
    store.config.sources[1].models = []
    assert hops() == []
    assert [row["id"] for row in menu()] == ["manual-row"]
    assert store.requested_model(backend) == mid
    store.config.sources[0].models = original
    assert [row["id"] for row in menu()] == [mid, "manual-row"]


def test_conflict_does_not_save_rank_or_membership_then_same_draft_can_commit(offered):
    service, store, backend, mid, _, _, menu, _ = offered
    agent = store.load().agents[backend]
    agent.models.append(ModelHubBackendModelConfig(id="remove-me"))
    baseline = menu()
    desired = [baseline[-1], baseline[0]]
    draft = deepcopy(desired)
    store.config.agents[backend].models[1].display_name = "concurrent edit"
    before = deepcopy(store.load().to_payload())
    with pytest.raises(ModelHubError) as exc:
        asyncio.run(service.set_agent_models(backend, baseline, desired))
    assert exc.value.code == "backend_model_conflict"
    store.config = ModelHubConfig.from_payload(store.load().to_payload())
    assert store.load().to_payload() == before
    store.config.agents[backend].models[1].display_name = None
    asyncio.run(service.set_agent_models(backend, baseline, draft))
    store.config = ModelHubConfig.from_payload(store.load().to_payload())
    assert [row['id'] for row in menu()] == [mid, "manual-row"]
    assert [row.id for row in store.config.agents[backend].models] == ["manual-row"]


def test_delete_from_open_draft_survives_withdrawal_and_return(offered):
    service, store, backend, mid, _, _, menu, hops = offered
    baseline = menu()
    listed = deepcopy(store.config.sources[0].models)
    for source in store.config.sources:
        source.models.clear()
    asyncio.run(service.set_agent_models(backend, baseline, [row for row in baseline if row['id'] != mid]))
    store.config = ModelHubConfig.from_payload(store.config.to_payload())
    store.config.sources[0].models = listed
    assert mid in store.config.agents[backend].removed_model_ids
    assert mid not in [row['id'] for row in menu()]
    assert hops() == []


def test_offer_delete_and_restore_through_catalog_are_not_membership(offered):
    service, store, backend, mid, _, _, menu, hops = offered
    original = menu()
    desired = [row for row in original if row['id'] != mid]
    asyncio.run(service.set_agent_models(backend, original, desired))
    store.config = ModelHubConfig.from_payload(store.config.to_payload())
    assert mid in store.config.agents[backend].removed_model_ids
    assert menu() == desired and not hops()
    asyncio.run(service.set_agent_models(backend, menu(), original))
    store.config = ModelHubConfig.from_payload(store.config.to_payload())
    assert mid not in store.config.agents[backend].removed_model_ids
    assert menu() == original and hops()
    assert all(row.id != mid for row in store.config.agents[backend].models)


@pytest.mark.parametrize('withdraw_b', [False, True], ids=['use-second-source', 'no-source-no-call'])
def test_launch_then_http_admission_uses_current_source_rows(offered, tmp_path, monkeypatch, withdraw_b):
    import aiohttp
    from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
    from modules.agents.model_hub import ModelHubRuntimeRouter

    service, store, backend, mid, a, b, menu, _ = offered
    calls = []
    invoke = service.adapter.invoke

    async def record(source_id, model_id, *args, **kwargs):
        calls.append((source_id, model_id))
        return await invoke(source_id, model_id, *args, **kwargs)

    monkeypatch.setattr(service.adapter, 'invoke', record)

    async def run():
        gateway = ModelHubTurnGateway(service)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway, overlay_path=tmp_path / 'overlay.json')
        try:
            launch = await router.resolve(backend, mid, process_scope='fixture', turn_id='fixture-turn')
            assert launch.source_id == a
            store.config.sources[0].models.clear()
            if withdraw_b:
                store.config.sources[1].models.clear()
            assert (mid in [row['id'] for row in menu()]) is not withdraw_b
            async with aiohttp.ClientSession(trust_env=False) as client:
                url = f'{launch.gateway_base_url}/v1/messages'
                headers = {'x-api-key': launch.gateway_token}
                body = {'model': mid, 'messages': [{'role': 'user', 'content': 'fixture'}], 'max_tokens': 8}
                if backend == 'codex':
                    url = f'{launch.gateway_base_url}/v1/responses'
                    headers = {'Authorization': f'Bearer {launch.gateway_token}',
                               'x-codex-turn-metadata': json.dumps(launch.gateway_request_metadata)}
                    body = {'model': mid, 'input': 'fixture', 'stream': False}
                async with client.post(url, headers=headers, json=body) as res:
                    assert (res.status >= 400 if withdraw_b else res.status == 200), await res.text()
            assert calls == ([] if withdraw_b else [(b, mid)])
            assert store.requested_model(backend) == mid
        finally:
            await gateway.close()

    asyncio.run(run())


def test_subscription_offer_uses_only_the_assigned_accounts_stored_rows(offered):
    service, store, backend, mid, a, b, menu, hops = offered
    first, second = store.config.sources
    for source in (first, second):
        source.kind = 'subscription'
    first.models.clear()  # This account's stored list does not include mid.
    agent = store.config.agents[backend]
    agent.sources.order = [a]
    assert mid not in [row['id'] for row in menu()]
    agent.sources.order = [a, b]
    assert hops() == [b]
    first.models = deepcopy(second.models)
    second.models.clear()
    assert hops() == [a]
    assert [row.id for row in agent.models] == ['manual-row']


def test_vibey_candidates_follow_own_assignments_without_equipping(offered):
    service, store, _, mid, a, b, _, _ = offered
    vibey = store.config.agents['vibey']
    vibey.sources.order = [b, a]
    before = deepcopy(store.config.to_payload())
    assert [row['id'] for row in asyncio.run(service.read_hub_offer_candidates('vibey'))] == [mid]
    assert store.config.to_payload() == before
    assert mid not in [row.id for row in vibey.models]
    vibey.removed_model_ids.append(mid)
    assert asyncio.run(service.read_hub_offer_candidates('vibey')) == []
    vibey.removed_model_ids.clear()
    vibey.sources.order.clear()
    assert asyncio.run(service.read_hub_offer_candidates('vibey')) == []


@pytest.mark.parametrize('offered', ['codex'], indirect=True)
def test_generated_codex_catalog_tracks_current_offers(offered, tmp_path, monkeypatch):
    from tests.test_codex_catalog_retention import agent as catalog_agent
    from vibe import backend_model_catalog

    service, store, _, mid, _, _, _, _ = offered
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(backend_model_catalog, '_export_codex_bundled_catalog',
                        lambda *_: b'{"models":[{"slug":"unrelated"}]}')
    codex = catalog_agent()
    codex.controller.model_hub_service = service

    async def run():
        try:
            catalog = await codex.prepare_model_hub_runtime()
            rows = json.loads(catalog.path.read_bytes())['models']
            selected, = [row for row in rows if row['slug'] == mid]
            assert selected['context_window'] == 123456
            for source in store.config.sources:
                source.models.clear()
            revised = await codex.prepare_model_hub_runtime()
            assert mid not in [row['slug'] for row in json.loads(revised.path.read_bytes())['models']]
        finally:
            await codex.adopt_model_hub_catalog()

    asyncio.run(run())
