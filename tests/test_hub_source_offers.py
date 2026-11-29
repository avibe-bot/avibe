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
        if ids:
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


@pytest.mark.parametrize('stale', ['withdrawn', 'needs_action'])
def test_stale_restore_cannot_manufacture_membership(offered, stale):
    service, store, backend, mid, a, b, menu, _ = offered
    original = menu()
    asyncio.run(service.set_agent_models(backend, original, original[:1]))
    draft = menu()
    for source in store.config.sources:
        if stale == 'withdrawn':
            source.models.clear()
        else:
            source.state.status = stale
            source.state.detail_key = 'models.source.needs_action.balance_exhausted'
    with pytest.raises(ModelHubError) as exc:
        asyncio.run(service.set_agent_models(backend, draft, original, expected_suppliers={
            mid: [{'source_id': sid, 'model_id': mid} for sid in [a, b]]}))
    assert exc.value.code in {'candidate_suppliers_changed', 'backend_model_conflict'}
    saved = ModelHubConfig.from_payload(store.config.to_payload()).agents[backend]
    assert mid in saved.removed_model_ids and mid not in [row.id for row in saved.models]


def test_stale_rank_refuses_combined_delete(offered):
    service, store, backend, _, _, _, menu, _ = offered
    store.config.agents[backend].models.append(ModelHubBackendModelConfig(id='remove-me'))
    baseline = menu()
    for source in store.config.sources:
        source.models.clear()
    before = deepcopy(store.config.to_payload())
    with pytest.raises(ModelHubError) as exc:
        asyncio.run(service.set_agent_models(backend, baseline, [baseline[2], baseline[0]]))
    assert exc.value.code == 'backend_model_conflict'
    assert ModelHubConfig.from_payload(store.config.to_payload()).to_payload() == before


def test_offer_guard_names_selected_model_before_unassign(offered):
    service, store, backend, mid, a, b, _, hops = offered
    service.named_agents_override = lambda name: [('my-agent', mid)] if name == backend else []
    with pytest.raises(ModelHubError) as exc:
        asyncio.run(service.set_agent_sources(backend, {'order': []}))
    plan = exc.value.data
    assert any('my-agent' in str(row) and mid in str(row) for row in plan['would_interrupt'])
    assert hops() == [a, b]
    asyncio.run(service.set_agent_sources(backend, {'order': [], 'force': True, **plan}))
    assert not hops() and not any(row.id == mid for row in store.config.agents[backend].models)


def test_chain_candidate_and_vibey_filter_unavailable_listings(offered):
    service, store, backend, mid, a, b, menu, _ = offered
    store.config.sources[0].state.status = 'needs_action'
    store.config.agents['vibey'].sources.order = [a, b]
    chain = asyncio.run(service.read_agent_chain(backend, mid))
    assert [hop['source_id'] for hop in chain['chain']] == [b]
    candidates = service.agent_model_candidates(backend)
    row, = [row for row in candidates['in_list'] if row['id'] == mid]
    assert [hop['source_id'] for hop in row['suppliers']] == [b]
    store.config.sources[1].state.status = 'error'
    assert mid not in [row['id'] for row in menu()]
    assert asyncio.run(service.read_hub_offer_candidates('vibey')) == []


def test_no_rank_for_restore_at_original_position(offered, monkeypatch):
    from dataclasses import replace
    service, store, backend, mid, _, _, menu, _ = offered
    other = 'gpt-9.8' if backend == 'codex' else 'claude-opus-9-8'
    source = store.config.sources[0]
    source.models.append(replace(source.models[0], id=other))
    describe = service._models_dev_descriptions
    def descriptions(ids, **kwargs):
        result = describe([mid], **kwargs)
        return {item: {**result[mid], 'display_name': item} for item in ids if item in {mid, other}}
    monkeypatch.setattr(service, '_models_dev_descriptions', descriptions)
    baseline = menu()
    assert [row['id'] for row in baseline] == ['manual-row', mid, other]
    asyncio.run(service.set_agent_models(backend, baseline, [baseline[0], baseline[2]]))
    asyncio.run(service.set_agent_models(backend, menu(), baseline))
    assert not store.config.agents[backend].model_order
    store.config.sources[0].models.reverse()
    assert [row['id'] for row in menu()] == ['manual-row', other, mid]


def test_builtin_picker_restores_offer_without_membership(offered, monkeypatch):
    service, store, backend, mid, _, b, menu, _ = offered
    original = menu()
    asyncio.run(service.set_agent_models(backend, original, original[:1]))
    store.config.sources[0].state.status = 'needs_action'
    store.config.sources[0].state.detail_key = 'models.source.needs_action.balance_exhausted'
    monkeypatch.setattr(service, '_current_builtin_models', lambda name: [{'id': mid}] if name == backend else [])
    candidate, = service.agent_model_candidates(backend)['builtin']
    assert [row['source_id'] for row in candidate['suppliers']] == [b]
    expected = {mid: [{'source_id': b, 'model_id': mid}]}
    addition = {k: v for k, v in candidate.items() if k != 'suppliers'}
    asyncio.run(service.set_agent_models(backend, menu(), [*menu(), addition], expected_suppliers=expected))
    assert mid in [row['id'] for row in menu()]
    assert mid not in [row.id for row in store.config.agents[backend].models]


def test_rename_rekeys_explicit_rank(offered):
    from storage.importer import ensure_sqlite_state
    ensure_sqlite_state()
    service, store, backend, mid, _, _, menu, _ = offered
    new = 'gpt-8.8' if backend == 'codex' else 'claude-opus-8-8'
    store.config.agents[backend].model_order = ['manual-row', mid]
    before = menu()
    asyncio.run(service.set_agent_models(backend, before, [{**before[0], 'id': new}, before[1]], renames={'manual-row': new}))
    assert [row['id'] for row in menu()] == [new, mid]
    assert store.config.agents[backend].model_order == [new, mid]


@pytest.mark.parametrize('offered', ['codex'], indirect=True)
def test_dispatch_repairs_effort_of_still_offered_model(offered):
    from unittest.mock import Mock
    from core.handlers.message_handler import MessageHandler
    from modules.im import MessageContext
    from modules.sessions_facade import SessionsFacade
    from tests.test_message_handler_typing import _StubController, _StubSessionHandler

    service, store, backend, mid, _, _, _, _ = offered
    for source in store.config.sources:
        source.models[0].reasoning_efforts = ['low']
    controller = _StubController(platform='avibe', ack_mode='reaction', typing_result=True)
    controller.model_hub_service = service
    sessions = Mock()
    sessions.is_message_in_processed_set.return_value = False
    sessions.try_add_to_processed_set.return_value = True
    sessions.succeed_retired_session_route.return_value = True
    controller.settings_manager.sessions = SessionsFacade(sessions)
    handler = MessageHandler(controller)
    handler.set_session_handler(_StubSessionHandler())
    row = dict(agent_id='agent-default', agent_backend=backend, model=mid, reasoning_effort='ultra')
    context = MessageContext(user_id='U1', channel_id='ses_wb', message_id='m1', platform='avibe',
                             platform_specific={'agent_run_target': {'agent_session_id': 'ses_wb', **row}})
    asyncio.run(handler.handle_user_message(context, 'fixture'))
    _, request = controller.agent_service.requests[0]
    assert (request.vibe_agent_model, request.vibe_agent_reasoning_effort) == (mid, 'low')
    assert sessions.succeed_retired_session_route.call_args.kwargs['reasoning_effort'] == ('ultra', 'low')
    assert [row.id for row in store.config.agents[backend].models] == ['manual-row']


def test_committed_rank_and_delete_survive_notification_failure(offered):
    service, store, backend, mid, _, _, menu, _ = offered
    store.config.agents[backend].models.append(ModelHubBackendModelConfig(id='remove-me'))
    baseline = menu()
    async def fail(_):
        raise OSError('notification unavailable')
    service.backend_catalog_changed = fail
    asyncio.run(service.set_agent_models(backend, baseline, [baseline[2], baseline[0]]))
    store.config = ModelHubConfig.from_payload(store.config.to_payload())
    assert [row['id'] for row in menu()] == [mid, 'manual-row']
    assert 'remove-me' in store.config.agents[backend].removed_model_ids
    assert backend in service._pending_builtin_catalog_refresh
    notified = []
    async def notify(name):
        notified.append(name)
    service.backend_catalog_changed = notify
    committed = deepcopy(store.config.to_payload())
    asyncio.run(service.set_agent_mode(backend, 'hub'))
    assert notified == [backend] and backend not in service._pending_builtin_catalog_refresh
    assert store.config.to_payload() == committed


@pytest.mark.asyncio
async def test_source_save_yields_while_reading_offer_metadata(offered, monkeypatch):
    import threading
    service, _, backend, _, a, b, _, _ = offered
    loop_thread = threading.get_ident()
    entered, release = threading.Event(), threading.Event()
    describe = service._models_dev_descriptions
    annotations = service.recovery.annotations
    def check_thread(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        entered.set()
        assert release.wait(timeout=3)
        return describe(*args, **kwargs)
    def check_recovery(*args, **kwargs):
        assert threading.get_ident() == loop_thread
        return annotations(*args, **kwargs)
    monkeypatch.setattr(service, '_models_dev_descriptions', check_thread)
    monkeypatch.setattr(service.recovery, 'annotations', check_recovery)
    write = asyncio.create_task(service.set_agent_sources(backend, {'order': [a, b]}))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert not write.done()
    finally:
        release.set()
        await write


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
                import threading
                owner_thread = threading.get_ident()
                describe = service._models_dev_descriptions
                def off_loop(*args, **kwargs):
                    assert threading.get_ident() != owner_thread
                    return describe(*args, **kwargs)
                monkeypatch.setattr(service, '_models_dev_descriptions', off_loop)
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
