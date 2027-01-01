"""A terminal renewal belongs to a grant, not to a page view or a request status."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from config.v2_config import ModelHubConfig
from core.handlers.model_hub.capability_evidence import identity_digest
from core.handlers.model_hub.service import ModelHubError
from tests.test_session_delivery_fsm import _fsm_schema_template, managers  # noqa: F401
from tests.test_model_hub_api import FakeInvokeHandle, _service, _set_claude_route_fixture, _v8_renewal_fixture
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime import client as engine


@pytest.fixture
def hub(tmp_path):
    service, store, adapter, source = _v8_renewal_fixture(tmp_path)
    grants = adapter.subscription_renewal_mark.__self__.state_store
    grants.write_oauth_auth_file('fixture.json', {
        'type': 'claude', 'prefix': grants.credential_metadata(source.credential_ref)['prefix'],
    })
    model = source.models[0].id
    _set_claude_route_fixture(store, (source.id,), model)
    store.config.sources[0] = source
    now = service.now()
    row = dict(provider='claude', name='fixture.json', requires_sign_in=True, renewal_state='sign_in_required',
               renewal_event={'occurred_at': (now - timedelta(minutes=1)).isoformat()},
               access_token_expires_at=(now + timedelta(hours=4)).isoformat())
    client = Mock()
    client.credential_inventory_v8.return_value = {'files': [row]}
    supervisor = SimpleNamespace(state_store=grants, client_if_running=lambda: client)
    runtime = CLIProxyEngineAdapter(supervisor=supervisor, state_store=grants)
    adapter.subscription_sign_in_required = runtime.subscription_sign_in_required
    adapter.invoke = AsyncMock(wraps=adapter.invoke)
    return SimpleNamespace(service=service, store=store, adapter=adapter, source=source, row=row,
                           model=model, now=now, inventory=client.credential_inventory_v8,
                           route=dict(backend='claude', model_id=model, request={}))


@pytest.mark.parametrize('legacy', [True, False])
@pytest.mark.parametrize('deadline', ['present', 'missing', 'unreadable'])
async def test_test_after_refusal_protects_only_through_access_expiry(hub, legacy, deadline):
    if legacy:
        hub.source.manual_test_identity = identity_digest(hub.source)
    else:
        assert (await hub.service.probe_source(hub.source.id, {'model': hub.model}))['reachable']
    for expiry in (None, 'bad', '2020-01-01T00:00:00', (hub.now + timedelta(hours=1)).isoformat()):
        hub.row['access_token_expires_at'] = expiry
        assert (await hub.service.read_sources())[0]['state']['status'] == 'standby'
    # A clock jump is not a second provider report. The engine owns access expiry.
    for hours in (1, -1, 8):
        hub.service.now = lambda hours=hours: hub.now + timedelta(hours=hours)
        assert (await hub.service.read_sources())[0]['state']['status'] == 'standby'
    hub.row['requires_sign_in'] = False
    assert (await hub.service.read_sources())[0]['state']['status'] == 'standby'
    if deadline == 'missing':
        del hub.row['access_token_expires_at']
    elif deadline == 'unreadable':
        hub.row['access_token_expires_at'] = 'bad'
    hub.row.update(requires_sign_in=True, renewal_state='expired_sign_in_required')
    assert (await hub.service.read_sources())[0]['state']['detail_key'] == 'models.source.needs_action.oauth_expired'
    await hub.service.refresh_source(hub.source.id)
    assert hub.store.load().sources[0].state.status == 'needs_action'
    hub.adapter.invoke.reset_mock()
    with pytest.raises(ModelHubError) as error:
        await hub.service.resolve(**hub.route)
    assert error.value.status == 409
    hub.adapter.invoke.assert_not_called()


@pytest.mark.parametrize('recovery', ['renewed', 'extended', 'inference'])
async def test_refusal_after_test_blocks_until_positive_recovery(tmp_path, hub, recovery):
    assert (await hub.service.probe_source(hub.source.id, {'model': hub.model}))['reachable']
    hub.row['renewal_event']['occurred_at'] = (hub.now + timedelta(minutes=1)).isoformat()
    service, store, _ = _service(tmp_path, hub.adapter)
    store.config = ModelHubConfig.from_payload(hub.store.config.to_payload())
    service.now = lambda: hub.now + timedelta(minutes=2)
    assert (await service.read_sources())[0]['state']['status'] == 'needs_action'
    hub.row.update(requires_sign_in=False, renewal_event=None)  # Restart is not renewal.
    assert (await service.read_sources())[0]['state']['status'] == 'needs_action'
    hub.row['requires_sign_in'] = True
    assert (await service.read_sources())[0]['state']['status'] == 'needs_action'
    assert len([event for event in service.events.list() if event['kind'] == 'needs_action']) == 1
    later = hub.now + timedelta(minutes=3)
    hub.row['requires_sign_in'] = recovery == 'inference'
    if recovery == 'renewed':
        hub.row.update(renewal_verified=True, last_renewal_verified_at=later.isoformat())
    elif recovery == 'inference':
        hub.row.update(inference_verified=True, last_inference_verified_at=later.isoformat(),
                       renewal_event={'occurred_at': (later - timedelta(seconds=5)).isoformat()})
    else:
        hub.row['access_token_expires_at'] = (later + timedelta(hours=4)).isoformat()
    service.now = lambda: later
    assert (await service.read_sources())[0]['state']['status'] == 'standby'
    assert (await service.read_sources())[0]['state']['status'] == 'standby'
    await service.resolve(**hub.route)


@pytest.mark.parametrize('stale', ['refused', 'expired', 'undated'])
async def test_stale_inference_cannot_reopen_a_refused_login(hub, stale):
    await hub.service.read_sources()
    served = hub.now + timedelta(minutes=1)
    hub.row.update(inference_verified=True, last_inference_verified_at=served.isoformat())
    if stale == 'refused':
        hub.row['renewal_event']['occurred_at'] = (served + timedelta(seconds=1)).isoformat()
    elif stale == 'expired':
        hub.row.update(access_token_expires_at=served.isoformat(), renewal_state='expired_sign_in_required')
    else:
        hub.row['renewal_event'] = None
    hub.service.now = lambda: served + timedelta(minutes=1)
    for _ in range(2):
        assert (await hub.service.read_sources())[0]['state']['status'] == 'needs_action'
    assert [e['kind'] for e in hub.service.events.list()] == ['needs_action']


@pytest.mark.parametrize('tested', [False, True])
@pytest.mark.parametrize('observed_first', [False, True])
async def test_verified_completion_after_refusal_protects_until_access_rejected(hub, tested, observed_first):
    if tested:
        assert (await hub.service.probe_source(hub.source.id, {'model': hub.model}))['reachable']
    hub.adapter.invoke.reset_mock()
    refusal = hub.now + timedelta(minutes=1)
    hub.row['renewal_event']['occurred_at'] = refusal.isoformat()
    hub.service.now = lambda: refusal
    grant = identity_digest(hub.store.load().sources[0])
    if observed_first:
        assert (await hub.service.read_sources())[0]['state']['status'] == 'needs_action'
        with pytest.raises(ModelHubError):
            await hub.service.resolve(**hub.route)
    hub.service.now = lambda: refusal + timedelta(minutes=2)
    hub.row.update(inference_verified=True, last_inference_verified_at=(refusal + timedelta(minutes=1)).isoformat())
    assert (await hub.service.read_sources())[0]['state']['status'] == 'standby'
    hub.row.update(unavailable=True, status='error', recovery_stage='sign_in_required',
                   next_retry_after=(refusal + timedelta(minutes=5)).isoformat())
    assert (await hub.service.read_sources())[0]['state']['status'] == 'standby'
    # The same access token was rejected early. No quota status, HTTP code or clock comparison is needed.
    hub.row.update(renewal_state='expired_sign_in_required', next_retry_after=None)
    del hub.row['access_token_expires_at']  # v8 drops it on rejection even before the original deadline.
    for _ in range(2):
        assert (await hub.service.read_sources())[0]['state']['status'] == 'needs_action'
    assert identity_digest(hub.store.load().sources[0]) == grant
    assert len([e for e in hub.service.events.list() if e['kind'] == 'needs_action']) == 1 + observed_first
    hub.adapter.invoke.assert_not_called()


@pytest.mark.parametrize('proof', ['test', 'inference'])
@pytest.mark.parametrize('refusal', ['tie', 'unknown', 'early_rejection'])
async def test_only_strictly_later_success_on_usable_access_can_protect(hub, proof, refusal):
    if proof == 'test':
        assert (await hub.service.probe_source(hub.source.id, {'model': hub.model}))['reachable']
    else:
        hub.row.update(inference_verified=True, last_inference_verified_at=hub.now.isoformat())
    if refusal == 'early_rejection':
        hub.row['renewal_state'] = 'expired_sign_in_required'
    else:
        hub.row['renewal_event']['occurred_at'] = hub.now.isoformat() if refusal == 'tie' else None
    assert (await hub.service.read_sources())[0]['state']['status'] == 'needs_action'


async def test_existing_expiry_gets_one_confirmation_and_no_duplicate_transition(hub):
    from config.v2_config import ModelHubSourceStateConfig

    hub.source.state = ModelHubSourceStateConfig(status='needs_action', detail_key='models.source.needs_action.oauth_expired')
    confirm = hub.adapter.subscription_renewal_mark = AsyncMock(wraps=hub.adapter.subscription_renewal_mark)
    for _ in range(2):
        assert (await hub.service.read_sources())[0]['state']['status'] == 'needs_action'
    assert sum(call.kwargs['confirm'] for call in confirm.await_args_list) == 1
    assert not hub.service.events.list()
    hub.row.update(requires_sign_in=False, renewal_verified=True,
                   last_renewal_verified_at=(hub.now + timedelta(minutes=1)).isoformat())
    assert (await hub.service.read_sources())[0]['state']['status'] == 'standby'


async def test_spare_checked_from_existing_schedule_without_a_viewer(hub, monkeypatch):
    import core.handlers.model_hub.service as module

    monkeypatch.setattr(module, '_BACKGROUND_DISCOVERY_TICK', timedelta(milliseconds=10))
    hub.store.config.agents['claude'].routes.clear()
    hub.source.manual_test_identity = identity_digest(hub.source)
    hub.row.update(access_token_expires_at=(hub.now - timedelta(seconds=1)).isoformat(),
                   renewal_state='expired_sign_in_required')
    hub.service.start_background_discovery()
    try:
        await _until(lambda: hub.store.load().sources[0].state.status == 'needs_action')
        hub.adapter.invoke.assert_not_called()
    finally:
        await hub.service.stop()


async def test_quota_refusal_requests_inventory_without_delaying_calls(hub, caplog):
    from core.handlers.model_hub.quota import SubscriptionQuotaError

    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(_bindings):
        started.set()
        await release.wait()
        raise RuntimeError('private diagnostic')

    hub.adapter.subscription_sign_in_required = blocked
    hub.adapter.subscription_quota = AsyncMock(side_effect=SubscriptionQuotaError('auth_expired'))
    try:
        await asyncio.wait_for(hub.service.quota_summary(), 2)
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(hub.service.resolve(**hub.route), 2)
        hub.adapter.invoke.assert_awaited_once()
    finally:
        release.set()
    await _until(lambda: 'subscription inventory' in caplog.text)
    assert 'private diagnostic' not in caplog.text
    assert hub.store.load().sources[0].state.status == 'standby'


async def _until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(.01)
    await asyncio.wait_for(wait(), 2)


@pytest.fixture
def ended(hub, monkeypatch):
    """The engine could not renew it, and does not say that the provider has refused it."""
    import core.handlers.model_hub.service as module
    from core.handlers.model_hub.quota import SubscriptionQuotaError

    awake = [1000.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: awake[0])
    hub.row.update(requires_sign_in=False, renewal_event=None, renewal_state='ok',
                   access_token_expires_at=(hub.now - timedelta(minutes=1)).isoformat(),
                   refresh_error={'code': 'network_error', 'message': 'private diagnostic'})
    hub.refused = SubscriptionQuotaError('auth_expired', status=401)
    hub.adapter.subscription_quota = AsyncMock(side_effect=hub.refused)

    async def rounds(*minutes):
        """The background rounds, so many minutes after each other."""
        for each in minutes:
            awake[0] += each * 60
            await hub.service.read_sources()
            await hub.service._show_ended_sign_ins()
        return hub.store.load().sources[0].state.status

    def ends(**when):
        hub.row['access_token_expires_at'] = (hub.now + timedelta(**when)).isoformat()

    hub.rounds, hub.ends = rounds, ends
    return hub


async def test_a_sign_in_that_ended_without_a_renewal_shows_it_once_and_comes_back(ended, caplog):
    """2027-01-01: for eight hours a spare stood as ready, and the one request it was tried for was refused."""
    assert await ended.rounds(0, 5) == 'standby'
    assert await ended.rounds(5) == 'needs_action'
    source = ended.store.load().sources[0]
    assert source.state.detail_key == 'models.source.needs_action.oauth_expired' and 'blocked_at' in source.subscription_times
    assert 'not renewed: network_error' in caplog.text and 'private diagnostic' not in caplog.text
    assert await ended.rounds(5, 5, 5) == 'needs_action'
    assert ended.adapter.subscription_quota.await_count == 3
    assert [event['kind'] for event in ended.service.events.list()] == ['needs_action']
    with pytest.raises(ModelHubError):
        await ended.service.resolve(**ended.route)
    ended.adapter.invoke.assert_not_called()
    ended.ends(hours=8)
    assert await ended.rounds(5) == 'standby'
    await ended.service.resolve(**ended.route)


@pytest.mark.parametrize('between', ['offline', 'region', 'limit', 'answered', 'renewed', 'asleep'])
async def test_the_ten_minutes_begin_anew_unless_it_is_refused_all_the_while(ended, between):
    """After a long time offline the first 401 only says that the net is back. The engine tries again within five minutes."""
    from core.handlers.model_hub.quota import SubscriptionQuotaError

    assert await ended.rounds(0, 5) == 'standby'
    if between == 'asleep':
        assert await ended.rounds(8 * 60) == 'standby'
    else:
        ended.adapter.subscription_quota.side_effect = {
            'offline': SubscriptionQuotaError('unavailable'), 'limit': SubscriptionQuotaError('rate_limited'),
            'region': SubscriptionQuotaError('auth_expired', status=403),
        }.get(between)
        if between == 'renewed':
            ended.ends(hours=8)
        assert await ended.rounds(5, 5, 5, 5) == 'standby'
        ended.ends(minutes=-1)
        ended.adapter.subscription_quota.side_effect = ended.refused
        assert await ended.rounds(5) == 'standby'
    assert await ended.rounds(5) == 'standby'
    assert await ended.rounds(5) == 'needs_action'


async def test_a_renewal_while_the_provider_is_asked_counts(ended):
    assert await ended.rounds(0, 5) == 'standby'

    async def renewed_meanwhile(*_):
        ended.ends(hours=8)
        raise ended.refused

    ended.adapter.subscription_quota.side_effect = renewed_meanwhile
    assert await ended.rounds(5) == 'standby'
    assert ended.service.events.list() == []


async def test_a_test_that_succeeds_while_the_provider_is_asked_counts(ended):
    assert await ended.rounds(0, 5) == 'standby'

    async def tested_meanwhile(*_):
        assert (await ended.service.probe_source(ended.source.id, {'model': ended.model}))['reachable']
        raise ended.refused

    ended.adapter.subscription_quota.side_effect = tested_meanwhile
    assert await ended.rounds(5) == 'standby'


async def test_listing_the_models_again_does_not_reopen_an_ended_sign_in(ended):
    """The engine lists them without asking the provider."""
    assert await ended.rounds(0, 5, 5) == 'needs_action'
    await ended.service.refresh_source(ended.source.id)
    assert await ended.rounds(5) == 'needs_action'
    ended.ends(hours=8)
    assert await ended.rounds(5) == 'standby'


async def test_opening_the_page_does_not_wait_for_a_provider_that_does_not_answer(ended):
    ended.adapter.subscription_quota = AsyncMock(side_effect=asyncio.Event().wait)
    for _ in range(3):
        assert (await asyncio.wait_for(ended.service.read_sources(), 2))[0]['state']['status'] == 'standby'
    ended.adapter.subscription_quota.assert_not_called()


@pytest.mark.parametrize('status', [401, 403, 429, 503])
async def test_quota_fault_is_not_renewal_evidence(hub, status):
    """MH-QUOTA-007: even an auth-expired quota report requires independent evidence."""
    from core.handlers.model_hub.quota import SubscriptionQuotaError

    hub.row['requires_sign_in'] = False
    reason = {401: 'auth_expired', 403: 'auth_expired', 429: 'rate_limited', 503: 'unavailable'}[status]
    hub.adapter.subscription_quota = AsyncMock(side_effect=SubscriptionQuotaError(reason))
    await hub.service.quota_summary()
    hub.adapter.subscription_quota.assert_awaited_once()
    if status in {401, 403}:
        await _until(lambda: hub.inventory.called)
    else:
        hub.inventory.assert_not_called()
    assert hub.store.load().sources[0].state.status == 'standby'


@pytest.mark.parametrize('local', [False, True])
async def test_only_engine_auth_unavailable_prompts_inventory(hub, local):
    raw = (b'{"type":"error","error":{"type":"api_error","message":"auth_unavailable: no auth available"}}'
           if local else b'{"error":{"type":"api_error","message":"unavailable"}}')
    outcome = engine._reduce_protocol_observation(
        engine.ProtocolObservation(outcome='failed_terminal', error_payload=raw, error_envelope_paths=(("error",),)),
        source=SimpleNamespace(protocol='anthropic', source_id=hub.source.id), model_id=hub.model,
        http_status=503, stream_started=False,
    )
    hub.adapter.invoke.return_value = FakeInvokeHandle(outcome)
    with pytest.raises(ModelHubError):
        await hub.service.resolve(**hub.route)
    hub.adapter.invoke.assert_awaited_once()
    if local:
        await _until(lambda: hub.store.load().sources[0].state.status == 'needs_action')
        hub.inventory.assert_called_once()
    else:
        hub.inventory.assert_not_called()
        assert hub.store.load().sources[0].state.status != 'needs_action'


async def test_quiet_hour_batches_ten_subscriptions_without_writes(hub, monkeypatch):
    import core.handlers.model_hub.service as module

    for i in range(9):
        hub.store.config.sources.append(replace(hub.source, id=f'src_other{i:05d}', credential_ref=f'cred_other{i}'))
    hub.adapter.subscription_sign_in_required = AsyncMock(return_value={})
    hub.store.save = Mock(wraps=hub.store.save)
    tick = module._BACKGROUND_DISCOVERY_TICK.total_seconds()
    async def advance(*, max_age=None):
        hub.service.now = lambda now=hub.service.now(): now + timedelta(seconds=tick)
        if hub.service.now() >= hub.now + timedelta(hours=1):
            hub.service._background_discovery_stop.set()
    monkeypatch.setattr(hub.service, '_refresh_due_sources_logged', advance)
    monkeypatch.setattr(module, '_BACKGROUND_DISCOVERY_TICK', timedelta(milliseconds=10))
    hub.service.start_background_discovery()
    try:
        await asyncio.wait_for(hub.service._background_discovery_task, 3)
        reads = hub.adapter.subscription_sign_in_required.await_args_list
        assert 1 <= len(reads) <= 12 and all(len(call.args[0]) == 10 for call in reads)
        hub.store.save.assert_not_called()
    finally:
        await hub.service.stop()


@pytest.mark.parametrize('timed', [True, False])
@pytest.mark.parametrize('case', ['alone', 'spare', 'reauth'])
async def test_quota_wait_after_terminal_refusal(hub, managers, case, timed, monkeypatch):
    from storage import message_deliveries as store
    from tests.test_quota_continuation import _cut, _observe
    from tests.test_session_delivery_fsm import _activate

    gate, _, db, _, starts = managers
    codex = hub.store.config.agents['codex']
    model = codex.models[0].id
    hub.source.models = [replace(hub.source.models[0], id=model)]
    ids = (hub.source.id, 'src_backup0001') if case == 'spare' else (hub.source.id,)
    _set_claude_route_fixture(hub.store, ids, model)
    hub.store.config.sources[0] = hub.source
    codex.sources.order = list(ids)
    codex.routes[model] = hub.store.config.agents['claude'].routes.pop(model)
    gate.controller.model_hub_service = hub.service
    gate._outage_binding_matches = AsyncMock(return_value=True)
    turn, _ = await _activate(gate)
    at = store._utc_instant(store.turn_now_iso())
    reset = (at + timedelta(hours=1)).isoformat()
    if case == 'alone':
        from tests.backend_failure_retry_helpers import seed_failed_notice
        from tests.test_quota_continuation import _evidence
        from tests.test_session_delivery_fsm import _seed_session

        _seed_session(db, 'earlier')
        with db.begin() as conn:
            seed_failed_notice(conn, session_id='earlier', evidence=_evidence(
                requested_model=model, reset_at=(at + timedelta(days=1)).isoformat(), source_id=hub.source.id,
            ))
    _cut(gate, turn, requested_model=model, reset_at=reset if timed else None, source_id=hub.source.id)
    starts.clear()
    hub.service.now = lambda: at
    hub.service.recovery.now = lambda: hub.service.now()
    hub.service.recovery.monotonic = lambda: (hub.service.now() - at).total_seconds()
    from config.v2_config import ModelHubSourceStateConfig
    for source in hub.store.config.sources:
        source.model_states[model] = ModelHubSourceStateConfig(
            status='cooldown', retry_at=reset, detail_key='models.source.cooldown.quota_exhausted',
        )
    await hub.service.read_sources()
    assert hub.store.load().sources[0].state.status == 'needs_action'
    await gate.recover_outage_head(_observe(gate))
    assert not starts
    if case == 'reauth':
        from core.handlers.model_hub.adapter import DiscoveredModel
        hub.adapter.discover_models = AsyncMock(return_value=(DiscoveredModel(id=model),))
        flow = (await hub.service.reauth_source(hub.source.id, {'acknowledge_irreversible': True}))['flow']['flow_id']
        old = hub.adapter.flows[flow]
        hub.adapter.flows[flow] = replace(old, state='success', credential_ref=hub.source.credential_ref)
        await hub.service.oauth_status(flow)
    monkeypatch.setattr(store, 'turn_now_iso', lambda: (at + timedelta(hours=2)).isoformat())
    hub.service.now = lambda: at + timedelta(hours=2)
    observation = _observe(gate)
    if case == 'alone':
        hub.store.recovery = True
        await gate.recover_outage_head(observation)
        hub.store.recovery = False
        status = hub.adapter.status
        hub.adapter.status = AsyncMock(side_effect=OSError())
        await gate.recover_outage_head(observation)
        hub.adapter.status = status
        assert not starts
    await gate.recover_outage_head(observation)
    await gate.recover_outage_head(observation)
    assert len(starts) == 1
    from core.handlers.model_hub.provenance import render_turn_outcome_copy
    from storage import quota_continuations as quota

    route = dict(backend='codex', model_id=model, request={})
    if case == 'alone':
        with pytest.raises(ModelHubError) as error:
            await hub.service.resolve(**route)
        projection = error.value.turn_outcome
        assert projection.quota_cut is None
        text = render_turn_outcome_copy(projection, 'en')
        assert hub.source.display_name in text and 'credential expired' in text
        hub.adapter.invoke.assert_not_called()
    else:
        await hub.service.resolve(**route)
        assert hub.adapter.invoke.await_args.args[0] == ids[-1]
    gate._terminalize_durable_turn(starts[0][0], 'failed' if case == 'alone' else 'completed',
                                  settled_by='result', evidence_kind='terminal_result')
    with db.connect() as conn:
        assert quota.pending(conn, observation.session_id) is None
        if case == 'alone':
            assert quota.pending(conn, 'earlier')['state'] == 'queued'


@pytest.mark.parametrize('remaining', ['runnable', 'cooling', 'quota', 'terminal', 'signin'])
async def test_three_due_sessions_share_one_route(hub, managers, remaining, monkeypatch):
    """Run the nonterminal cases against the base with the identical delivery history."""
    from config.v2_config import ModelHubSourceStateConfig
    from core.handlers.model_hub.provenance import render_turn_outcome_copy
    from storage import message_deliveries as store, quota_continuations as quota
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import _evidence
    from tests.test_session_delivery_fsm import _seed_session

    gate, _, db, _, starts = managers
    gate.controller.model_hub_service = hub.service
    gate._outage_binding_matches = AsyncMock(return_value=True)
    agent = hub.store.config.agents['codex']
    model = agent.models[0].id
    ids = [hub.source.id] if remaining in ('terminal', 'signin') else [hub.source.id, 'src_backup0001']
    _set_claude_route_fixture(hub.store, tuple(ids), model)
    agent.sources.order = ids
    agent.routes[model] = hub.store.config.agents['claude'].routes.pop(model)
    hub.source.models = [replace(hub.source.models[0], id=model)]
    hub.source.state = ModelHubSourceStateConfig(status='needs_action', detail_key='models.source.needs_action.oauth_expired')
    hub.store.config.sources[0] = hub.source
    at = store._utc_instant(store.turn_now_iso())
    reset = (at + timedelta(hours=1)).isoformat()
    if remaining in ('cooling', 'quota'):
        reason = 'quota_exhausted' if remaining == 'quota' else 'rate_limited'
        hub.store.config.sources[1].model_states[model] = ModelHubSourceStateConfig(
            status='cooldown', retry_at=(at + timedelta(hours=3)).isoformat(), detail_key=f'models.source.cooldown.{reason}',
        )
    for i in range(3):
        sid = f'waiting-{i}'
        _seed_session(db, sid)
        with db.begin() as conn:
            seed_failed_notice(conn, session_id=sid, evidence=_evidence(
                requested_model=model, reset_at=reset, source_id=hub.source.id,
            ))
    monkeypatch.setattr(store, 'turn_now_iso', lambda: (at + timedelta(hours=2)).isoformat())
    hub.service.now = lambda: at + timedelta(hours=2)
    hub.service.recovery.now = hub.service.now
    observed, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    by_id = {obs.delivery_id: obs for obs in observed}
    with db.connect() as conn:
        fifo = [by_id[row['id']] for row in store.outage_holds(conn, ('codex', model))]
    assert len(fifo) == 3
    outcomes = []
    for obs in [*reversed(fifo[1:]), *fifo, *fifo]:
        count = len(starts)
        await gate.recover_outage_head(obs)
        if len(starts) == count:
            continue
        assert len(starts) == count + 1
        trial = starts[-1][0]
        with db.connect() as conn:
            assert store.get_turn(conn, trial)['session_id'] == obs.session_id
        try:
            await hub.service.resolve(backend='codex', model_id=model, request={})
        except ModelHubError as exc:
            assert exc.status == 409 and exc.turn_outcome.quota_cut is None
            assert 'credential expired' in render_turn_outcome_copy(exc.turn_outcome, 'en')
            outcome = 'failed'
        else:
            outcome = 'completed'
        outcomes.append((obs.session_id, outcome))
        gate._terminalize_durable_turn(trial, outcome, settled_by='result', evidence_kind='terminal_result')
        if remaining == 'signin' and count == 0:
            from core.handlers.model_hub.adapter import DiscoveredModel
            hub.adapter.discover_models = AsyncMock(return_value=(DiscoveredModel(id=model),))
            flow = (await hub.service.reauth_source(hub.source.id, {'acknowledge_irreversible': True}))['flow']['flow_id']
            hub.adapter.flows[flow] = replace(hub.adapter.flows[flow], state='success', credential_ref=hub.source.credential_ref)
            await hub.service.oauth_status(flow)
    expected = {'runnable': ['completed'] * 3, 'terminal': ['failed'] * 3, 'signin': ['failed', 'completed', 'completed']}
    assert outcomes == list(zip([o.session_id for o in fifo], expected.get(remaining, [])))
    assert hub.adapter.invoke.await_count == expected.get(remaining, []).count('completed')
    with db.connect() as conn:
        assert all(bool(quota.pending(conn, o.session_id)) == (not outcomes) for o in fifo)


async def test_inventory_cannot_overwrite_settings_saved_during_confirmation(tmp_path, hub, monkeypatch):
    from core.handlers.model_hub.service import V2ModelHubConfigStore
    from core.services.settings import default_config
    from config.v2_config import V2Config

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    config = default_config()
    config.model_hub = hub.store.config
    config.save()
    hub.service.store = V2ModelHubConfigStore()
    confirm = hub.adapter.subscription_renewal_mark

    async def racing(*args, **kwargs):
        config = V2Config.load()
        config.model_hub.sources[0].display_name = 'Fresh settings'
        config.save()
        return await confirm(*args, **kwargs)

    hub.adapter.subscription_renewal_mark = racing
    await hub.service.read_sources()
    assert V2Config.load().model_hub.sources[0].display_name == 'Fresh settings'
    hub.adapter.subscription_renewal_mark = confirm
    await hub.service.read_sources()
    current = V2Config.load().model_hub.sources[0]
    assert current.state.status == 'needs_action' and current.display_name == 'Fresh settings'
