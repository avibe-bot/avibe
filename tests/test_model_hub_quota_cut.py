"""A Hub Turn's quota cut: the exact evidence its terminal producer classified (Q1)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import aiohttp
import pytest

from config.v2_config import (
    ModelHubBackendModelConfig, ModelHubRouteConfig, ModelHubRouteHopConfig, ModelHubSourceStateConfig,
)
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.classification import ResolutionDecision, classify_outcome
from core.handlers.model_hub.provenance import (
    AttemptIdentity,
    BoundedProvenanceStore,
    QuotaCutEvidence,
    QuotaNotice,
    TurnCorrelationRegistry,
    TurnOutcomeProjectionInput,
    TurnSupplyBlocker,
    TurnSupplyFacts,
    produce_turn_outcome,
)
from core.handlers.model_hub.service import ModelHubError
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.run_settlement import SETTLED_BY_STOPPED, SETTLED_BY_TERMINAL_RESULT
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests import test_model_hub_retry_lifecycle as lifecycle
from tests.test_model_hub_l3 import InvokeHandle, LiveInvokeHandle, _outcome, _source
from tests.test_model_hub_retry_lifecycle import configured_service, gateway_client
from tests.test_model_hub_vibey_consumer import _vibey_service


TURN = "turn_lifecycle"
CAP_HEADERS = "anthropic-ratelimit-unified-"


def _received(hours_ago: float = 0) -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=hours_ago)


def _quota(source_id: str, **changes):
    return replace(_outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="quota_exhausted", source_id=source_id), **changes)


def _cap_headers(received: datetime, seconds: int) -> tuple[tuple[str, str], ...]:
    return (
        (f"{CAP_HEADERS}status", "rejected"),
        (f"{CAP_HEADERS}5h-status", "rejected"),
        (f"{CAP_HEADERS}5h-reset", str(int(received.timestamp()) + seconds)),
    )


async def _post_turn(service, model: str, *, requests: int = 1):
    """One Codex Turn through the real gateway; returns what its dispatcher would read."""

    async with gateway_client(service, "codex", model) as (gateway, client, url, headers):
        for _ in range(requests):
            async with client.post(url, headers=headers, json={"model": "shared-model"}) as response:
                await response.read()
        registry = gateway.correlation
        return (
            registry.quota_cut_facts(TURN, backend="codex"),
            registry.unprocessed_route_failure_facts(TURN, backend="codex"),
            registry.terminal_projection(TURN, backend="codex"),
        )


TEAM = "src_quota0001"
BACKUP = "src_backup001"
RESET_RECEIVED = _received()
LEAST = "two minutes from now"  # Named and already over: it is asked again after the least wait, and the chat says so.


AWAY = "away"  # Instead of a reset: not its quota, the provider could not be reached. Nobody knows until when.


# (outcomes, two hops, expected facts as (source, reset seconds after receipt | None | AWAY, streamed, output) or None,
#  whether the unchanged outage predicate still sees an unprocessed refusal)
ATTEMPT_CASES = {
    "pre_output_quota": ([_quota(TEAM)], False, (TEAM, None, False, False), True),
    "usage_cap_reset": (
        [_quota(TEAM, error_code="usage_limit_reached", response_received_at=RESET_RECEIVED, quota_reset_advice="3600")],
        False, (TEAM, 3600, False, False), True,
    ),
    "expired_usage_cap_reset": (
        [_quota(TEAM, error_code="usage_limit_reached", response_received_at=_received(2), quota_reset_advice="3600")],
        False, (TEAM, LEAST, False, False), True,
    ),
    "claude_cap_header_reset": (
        [replace(
            _outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error", source_id=TEAM),
            response_received_at=RESET_RECEIVED, claude_rate_limit_headers=_cap_headers(RESET_RECEIVED, 18000),
        )],
        False, (TEAM, 18000, False, False), True,
    ),
    "explicit_quota_with_claude_cap_reset": (
        [_quota(TEAM, response_received_at=RESET_RECEIVED, claude_rate_limit_headers=_cap_headers(RESET_RECEIVED, 18000))],
        False, (TEAM, 18000, False, False), True,
    ),
    "retry_after_is_not_a_reset": (
        [_quota(TEAM, response_received_at=RESET_RECEIVED, retry_after="600")], False, (TEAM, None, False, False), True,
    ),
    "prose_is_not_a_reset": (
        [_quota(TEAM, response_received_at=RESET_RECEIVED, upstream_detail="Quota exceeded. Resets in 1h0m0s.")],
        False, (TEAM, None, False, False), True,
    ),
    "quota_copy_on_a_rate_limit": (
        [replace(
            _outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error", source_id=TEAM),
            response_received_at=RESET_RECEIVED,
            upstream_detail="Individual quota reached. Please upgrade your subscription. Resets in 59h46m40s.",
        )] * 2,
        False, (TEAM, 215200, False, False), True,  # It says itself that it is a quota, and until when.
    ),
    # A rate limit is retried once inside the recovery window before the Turn ends.
    "bare_429": (
        [_outcome(RawOutcomeKind.HTTP_ERROR, status=429, source_id=TEAM)] * 2, False, (TEAM, AWAY, False, False), True,
    ),
    "server_errors_until_the_window_closes": (
        [_outcome(RawOutcomeKind.HTTP_ERROR, status=503, source_id=TEAM)] * 4, False, (TEAM, AWAY, False, False), True,
    ),
    "a_line_that_is_down": (
        [_outcome(RawOutcomeKind.NETWORK_ERROR, source_id=TEAM)] * 12, False, (TEAM, AWAY, False, False), True,
    ),
    "a_refused_key_waits_for_nobody": (
        [_outcome(RawOutcomeKind.HTTP_ERROR, status=401, source_id=TEAM)], False, None, False,
    ),
    "generic_rate_limit": (
        [_outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error", source_id=TEAM)] * 2,
        False, (TEAM, AWAY, False, False), True,
    ),
    "success": ([_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=TEAM)], False, None, False),
    "streamed_quota_without_copy": (
        [_quota(TEAM, http_status=200, stream_started=True)], False, (TEAM, None, True, True), False,
    ),
    "streamed_server_error": (
        [_outcome(RawOutcomeKind.HTTP_ERROR, status=200, code="server_error", source_id=TEAM, stream_started=True)],
        False, None, False,
    ),
    "second_hop_runs_out": (
        [_outcome(RawOutcomeKind.HTTP_ERROR, status=503, source_id=TEAM), _quota(BACKUP)],
        True, (BACKUP, None, False, False), True,
    ),
    "both_hops_run_out": ([_quota(TEAM), _quota(BACKUP)], True, (BACKUP, None, False, False), True),
    "first_hop_quota_then_outage": (
        [_quota(TEAM), _outcome(RawOutcomeKind.HTTP_ERROR, status=503, source_id=BACKUP)], True,
        (BACKUP, AWAY, False, False), True,
    ),
}


@pytest.mark.parametrize("case", ATTEMPT_CASES)
async def test_a_quota_cut_names_the_hop_whose_own_verdict_ended_the_turn(tmp_path, case):
    outcomes, two_hops, expected, unprocessed = ATTEMPT_CASES[case]
    sources = [_source(TEAM, "Team"), *([_source(BACKUP, "Backup")] if two_hops else [])]
    service, clock, models = configured_service(tmp_path, sources=sources, outcomes=outcomes)
    clock.offset = time.time() - clock.now().timestamp()
    if two_hops:
        # One walk: a recovery wait would re-attempt the hop that failed for another reason.
        service.recovery.window_seconds = 0

    facts, outage, projection = await _post_turn(service, models["codex"])

    if expected is None:
        assert facts is None
    else:
        source_id, reset_seconds, streamed, output = expected
        assert facts is not None
        assert (facts.cause, facts.backend, facts.requested_model) == ("quota_exhausted", "codex", models["codex"])
        assert (facts.source_id, facts.source_label) == (source_id, "Team" if source_id == TEAM else "Backup")
        assert facts.away is (reset_seconds is AWAY)
        assert facts.paced is (reset_seconds == 215200)
        if reset_seconds is AWAY:
            assert facts.reset_at is None
        elif reset_seconds is LEAST:
            assert facts.reset_at is not None
            assert 110 < (facts.reset_at - datetime.now(timezone.utc)).total_seconds() <= 121
        else:
            assert facts.reset_at == (
                RESET_RECEIVED + timedelta(seconds=reset_seconds) if reset_seconds is not None else None
            )
        assert (facts.stream_started, facts.model_output_possible) == (streamed, output)
        if streamed:
            assert projection.quota_notice is None  # A streamed cut carries no quota copy.
    # The outage predicate is separate: a quota diagnostic never widens it.
    assert (outage is not None) is unprocessed


async def test_a_quota_cut_after_a_served_request_is_a_cut_but_not_an_unprocessed_input(tmp_path):
    service, clock, models = configured_service(tmp_path, sources=[_source(TEAM, "Team")], outcomes=[
        _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=TEAM), _quota(TEAM),
    ])
    facts, outage, _projection = await _post_turn(service, models["codex"], requests=2)
    assert facts is not None and facts.source_id == TEAM
    assert (facts.stream_started, facts.model_output_possible) == (False, True)
    assert outage is None


def _cooldown(reason: str) -> ModelHubSourceStateConfig:
    retry_at = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    return ModelHubSourceStateConfig(status="cooldown", retry_at=retry_at, detail_key=f"models.source.cooldown.{reason}")


# A first Turn's refusal (or saved cooldowns per hop), then the facts of a second Turn that finds every hop blocked.
BLOCKED_CASES = {
    "live_quota_with_reset": (
        _quota(TEAM, error_code="usage_limit_reached", response_received_at=RESET_RECEIVED, quota_reset_advice="3600"),
        (), 3600,
    ),
    "live_quota_with_claude_cap_reset": (
        _quota(TEAM, response_received_at=RESET_RECEIVED, claude_rate_limit_headers=_cap_headers(RESET_RECEIVED, 18000)),
        (), 18000,
    ),
    "live_rate_limit_that_declares_a_quota": (
        replace(
            _outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error", source_id=TEAM),
            response_received_at=RESET_RECEIVED, retry_after="600",
            upstream_detail="Individual quota reached. Please upgrade your subscription. Resets in 1h0m0s.",
        ), (), 3600,
    ),
    "live_quota_without_reset": (_quota(TEAM, response_received_at=RESET_RECEIVED), (), None),
    "restored_quota_cooldown": (None, ("quota_exhausted",), None),
    "restored_rate_limit_cooldown": (None, ("rate_limited",), AWAY),
    "mixed_quota_then_rate_limit": (None, ("quota_exhausted", "rate_limited"), AWAY),
    "mixed_rate_limit_then_quota": (None, ("rate_limited", "quota_exhausted"), AWAY),
    "away_beside_a_source_that_needs_him": (None, ("rate_limited", "needs_him"), "none"),
}


@pytest.mark.parametrize("case", BLOCKED_CASES)
async def test_a_route_blocked_by_quota_names_its_first_hop_and_only_a_live_trusted_reset(tmp_path, case):
    refusal, saved, expected_reset = BLOCKED_CASES[case]
    sources = [_source(TEAM, "Team"), _source(BACKUP, "Backup")][:max(1, len(saved))]
    for source, reason in zip(sources, saved):
        source.state = _cooldown(reason) if reason != "needs_him" else ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.credential_invalid")
    service, clock, models = configured_service(tmp_path, sources=sources, outcomes=[refusal] if refusal else [])
    clock.offset = time.time() - clock.now().timestamp()
    if refusal is not None:
        await _post_turn(service, models["codex"])  # An earlier Turn runs the Source out.
        if case == "live_quota_with_claude_cap_reset":
            # Claude's headers on an already-classified quota feed the facts only; the cooldown keeps its ladder.
            cooled = service.store.load().sources[0].state_for("shared-model")
            assert datetime.fromisoformat(cooled.retry_at) < RESET_RECEIVED + timedelta(seconds=1800)

    facts, _outage, projection = await _post_turn(service, models["codex"])

    assert (projection.outcome, projection.discriminator) == ("no_candidate", "blocked_supply_state")
    if expected_reset == "none":
        assert facts is None
        return
    assert facts is not None
    away = expected_reset is AWAY
    first = "Backup" if case == "mixed_quota_then_rate_limit" else "Team"  # The first one that is away.
    assert (facts.source_label, facts.away, facts.stream_started, facts.model_output_possible) == (
        first, away, False, False,
    )
    assert facts.paced is (case == "live_rate_limit_that_declares_a_quota")
    assert facts.reset_at == (RESET_RECEIVED + timedelta(seconds=expected_reset) if expected_reset and not away else None)


async def test_a_half_open_trial_held_by_another_request_is_not_a_quota_cut(tmp_path):
    service, clock, models = configured_service(tmp_path, sources=[_source(TEAM, "Team")], outcomes=[_quota(TEAM)])
    await _post_turn(service, models["codex"])
    clock.advance(301)  # The quota cooldown is over; another request now holds the half-open trial.
    source = service.store.load().sources[0]
    assert service.recovery.claim(source, "shared-model", service._reserve_settlement_generation(source.id))

    facts, _outage, projection = await _post_turn(service, models["codex"])

    assert len(service.adapter.invocations) == 1  # This Turn attempted nothing.
    assert projection is not None and facts is None


async def test_a_newer_backend_failure_replaces_an_earlier_quota_cut(tmp_path):
    service, clock, models = configured_service(tmp_path, sources=[_source(TEAM, "Team")], outcomes=[_quota(TEAM)])
    async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
        async with client.post(url, headers=headers, json={"model": "shared-model"}) as response:
            await response.read()
        registry = gateway.correlation
        assert registry.quota_cut_facts(TURN, backend="codex") is not None
        outage = registry.unprocessed_route_failure_facts(TURN, backend="codex")
        # A second request opens, then the backend reports its connection failure before any attempt.
        registry.gateway_terminalizer(backend="codex", token=headers["Authorization"].removeprefix("Bearer "))
        assert registry.quota_cut_facts(TURN, backend="codex") is None
        registry.fail_hub_attempt(TURN, error_kind="connection_error", diagnostic="connection reset")
        assert registry.quota_cut_facts(TURN, backend="codex") is None
        # The outage predicate answers exactly as it did before this change.
        assert registry.unprocessed_route_failure_facts(TURN, backend="codex") == outage


@pytest.mark.parametrize("backup_runnable", [False, True])
async def test_a_streamed_quota_on_a_route_that_now_owes_an_action_is_not_a_cut(tmp_path, backup_runnable):
    sources = [_source(TEAM, "Team"), *([_source(BACKUP, "Backup")] if backup_runnable else [])]
    service, clock, models = configured_service(
        tmp_path, sources=sources, outcomes=[_quota(TEAM, http_status=200, stream_started=True)],
    )
    service.recovery.window_seconds = 0
    invoke = service.adapter.invoke

    async def revoked_during_the_call(*args, **kwargs):
        handle = await invoke(*args, **kwargs)
        service.store.config.sources[0].state = ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.credential_revoked",
        )
        return handle

    service.adapter.invoke = revoked_during_the_call
    facts, _outage, projection = await _post_turn(service, models["codex"])

    assert projection.discriminator == "streamed_fallback" and projection.supply_facts is None
    # Only a route that can still take the request makes the streamed quota a cut.
    assert (facts is not None) is backup_runnable
    if backup_runnable:
        assert (facts.source_id, facts.stream_started) == (TEAM, True)


@pytest.mark.parametrize("interleaving,cut", [
    ("acknowledged_before_settlement", True),
    ("acknowledged_after_eof", True),
    ("replaced_by_a_newer_backend_error", False),
    ("stopped", False),
    ("stale_peer_open", False),
    # The report arrives before the attempt settled at all: it is the Turn's own ending.
    ("reported_before_the_attempt_settled", False),
])
async def test_a_streamed_quota_survives_an_acknowledgement_that_outruns_its_settlement(tmp_path, interleaving, cut):
    service, clock, models = configured_service(tmp_path, sources=[_source(TEAM, "Team")])
    service.adapter.live_handles.append(LiveInvokeHandle(
        _quota(TEAM, http_status=200, stream_started=True),
        (b'data: {"type":"response.output_text.delta","sequence_number":1,"delta":"partial"}\n\n',),
    ))
    paused, release = asyncio.Event(), asyncio.Event()
    # The caller already holds the forwarded quota frame while the held step runs.
    step = "_classify_credential_outcome" if interleaving == "reported_before_the_attempt_settled" else "_settle_fallback_source"
    original = getattr(service, step)

    async def held(*args, **kwargs):
        paused.set()
        await release.wait()
        return await original(*args, **kwargs)

    setattr(service, step, held)
    async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
        registry = gateway.correlation

        async def post():
            async with client.post(url, headers=headers, json={"model": "shared-model", "stream": True}) as response:
                await response.read()

        def acknowledge():
            registry.fail_hub_attempt(TURN, error_kind="provider_error", diagnostic="quota reached")

        request = asyncio.create_task(post())
        await asyncio.wait_for(paused.wait(), 10)
        if interleaving == "acknowledged_before_settlement":
            acknowledge()
            # What the dispatcher reads when the backend's terminal result arrives now.
            early = registry.quota_cut_facts(TURN, backend="codex")
            assert early is not None and (early.source_id, early.stream_started) == (TEAM, True)
        elif interleaving == "reported_before_the_attempt_settled":
            acknowledge()
        elif interleaving == "replaced_by_a_newer_backend_error":
            registry.gateway_terminalizer(backend="codex", token=headers["Authorization"].removeprefix("Bearer "))
            acknowledge()
        elif interleaving == "stopped":
            registry.close_turn_admission(TURN, settled_by=SETTLED_BY_STOPPED)
        elif interleaving == "stale_peer_open":
            registry.gateway_terminalizer(backend="codex", token=headers["Authorization"].removeprefix("Bearer "))
        release.set()
        await asyncio.wait_for(request, 10)
        if interleaving == "acknowledged_after_eof":
            acknowledge()
        facts = registry.quota_cut_facts(TURN, backend="codex")

    assert (facts is not None) is cut
    if cut:
        assert (facts.source_id, facts.source_label, facts.stream_started, facts.model_output_possible) == (
            TEAM, "Team", True, True,
        )


STREAMED_QUOTA_CHUNK = b'data: {"type":"response.output_text.delta","sequence_number":1,"delta":"partial"}\n\n'


async def _held_streamed_quota(service, model, *, while_held, ack_before_release: bool):
    """Stream a quota cut, hold its settlement, run ``while_held``, acknowledge in either order, return the facts."""

    paused, release = asyncio.Event(), asyncio.Event()
    settle = service._settle_fallback_source

    async def held(*args, **kwargs):
        paused.set()
        await release.wait()
        return await settle(*args, **kwargs)

    service._settle_fallback_source = held
    async with gateway_client(service, "codex", model) as (gateway, client, url, headers):
        registry = gateway.correlation

        async def post(**body):
            async with client.post(url, headers=headers, **body) as response:
                await response.read()
                return response.status

        request = asyncio.create_task(post(json={"model": "shared-model", "stream": True}))
        try:
            await asyncio.wait_for(paused.wait(), 10)
            await while_held(post)
            if ack_before_release:
                registry.fail_hub_attempt(TURN, error_kind="provider_error", diagnostic="quota reached")
        finally:
            release.set()
        await asyncio.wait_for(request, 10)
        if not ack_before_release:
            registry.fail_hub_attempt(TURN, error_kind="provider_error", diagnostic="quota reached")
        return registry.quota_cut_facts(TURN, backend="codex")


async def _nothing(_post):
    return None


@pytest.mark.parametrize("ack_before_release", [True, False], ids=["early_ack", "late_ack"])
@pytest.mark.parametrize("backup,cut", [("needs_action", False), ("runnable", True)])
async def test_a_streamed_cut_is_judged_on_the_route_after_its_hop_cools(tmp_path, ack_before_release, backup, cut):
    backup_source = _source(BACKUP, "Backup")
    if backup == "needs_action":
        backup_source.state = ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.credential_revoked",
        )
    service, clock, models = configured_service(tmp_path, sources=[_source(TEAM, "Team"), backup_source])
    service.adapter.live_handles.append(
        LiveInvokeHandle(_quota(TEAM, http_status=200, stream_started=True), (STREAMED_QUOTA_CHUNK,)),
    )
    facts = await _held_streamed_quota(service, models["codex"], while_held=_nothing, ack_before_release=ack_before_release)
    assert (facts is not None) is cut
    if cut:
        assert (facts.source_id, facts.stream_started) == (TEAM, True)


@pytest.mark.parametrize("ack_before_release", [True, False], ids=["early_ack", "late_ack"])
@pytest.mark.parametrize("later", ["served", "invalid_body"])
async def test_a_later_request_that_ends_while_a_streamed_cut_settles_replaces_it(tmp_path, ack_before_release, later):
    service, clock, models = configured_service(tmp_path, sources=[_source(TEAM, "Team")])
    service.adapter.live_handles.extend([
        LiveInvokeHandle(_quota(TEAM, http_status=200, stream_started=True), (STREAMED_QUOTA_CHUNK,)),
        LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=TEAM), (b"{}",)),
    ])

    async def second_request(post):
        # The caller read the quota frame and already sent its next request on the same Turn.
        if later == "served":
            assert await post(json={"model": "shared-model"}) == 200
        else:
            assert await post(data=b"not json") == 400

    facts = await _held_streamed_quota(
        service, models["codex"], while_held=second_request, ack_before_release=ack_before_release,
    )
    assert facts is None


def _vibey_router(tmp_path, handles):
    source = _source(TEAM, "Team", vendor="anthropic", protocol="anthropic")
    service = _vibey_service(tmp_path, [source], handles=handles)
    gateway = ModelHubTurnGateway(service)
    return service, gateway, ModelHubRuntimeRouter(service=service, turn_gateway=gateway)


async def _vibey_post(router, turn_id: str):
    hop = await router.resolve_hop("menu-alias", process_scope="vibey:quota", turn_id=turn_id)
    async with aiohttp.ClientSession(trust_env=False) as client:
        async with client.post(
            f'{hop["base_url"]}/messages',
            headers={"Authorization": f'Bearer {hop["token"]}', **hop["request_headers"]},
            json={"model": hop["runtime_model"], "messages": [{"role": "user", "content": "ping"}]},
        ) as response:
            await response.read()


@pytest.mark.parametrize("seconds", [None, 3600])
async def test_a_launch_onto_a_quota_blocked_route_reaches_its_cut_through_the_gateway(tmp_path, seconds):
    from core.handlers.model_hub.retry import RECOVERY_WINDOW_SECONDS

    service, gateway, router = _vibey_router(tmp_path, [])
    # The helper normally opts out. A person's new request uses the real
    # recovery window even when the route has no runnable source.
    service.recovery.window_seconds = RECOVERY_WINDOW_SECONDS
    source = service.store.load().sources[0]
    received = _received()
    await service._settle_fallback_source(
        source, ResolutionDecision("fallback", reason="quota_exhausted", cooldown_seconds=300),
        backend="vibey", model_id="menu-alias", target_model_id=source.models[0].id,
        settlement_generation=service._reserve_settlement_generation(source.id, model_id=source.models[0].id),
        outcome=_quota(TEAM, response_received_at=received, quota_reset_advice=str(seconds) if seconds else None),
    )
    try:
        await _vibey_post(router, "turn-blocked")
        facts = gateway.correlation.quota_cut_facts("turn-blocked", backend="vibey")
    finally:
        await gateway.close()
    assert service.adapter.invocations == []
    assert facts is not None
    assert (facts.backend, facts.requested_model, facts.source_id, facts.reset_at) == (
        "vibey", "menu-alias", TEAM, received + timedelta(seconds=seconds) if seconds else None,
    )


async def test_a_later_refusal_replaces_an_earlier_streamed_cut(tmp_path):
    service, gateway, router = _vibey_router(
        tmp_path, [InvokeHandle(_quota(TEAM, http_status=200, stream_started=True))],
    )
    service.recovery.window_seconds = 0
    try:
        await _vibey_post(router, "turn-relaunch")
        registry = gateway.correlation
        assert registry.quota_cut_facts("turn-relaunch", backend="vibey") is not None
        service.store.config.sources[0].state = ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.credential_revoked",
        )
        await _vibey_post(router, "turn-relaunch")
        assert registry.quota_cut_facts("turn-relaunch", backend="vibey") is None
    finally:
        await gateway.close()


def _registry(tmp_path):
    registry = TurnCorrelationRegistry(BoundedProvenanceStore(tmp_path / "records.json"))
    token = registry.credentials("codex", "fixture", "turn-live")
    registry.begin_gateway_request(backend="codex", token=token, requested_model_id="shared-model")
    return registry


def _evidence(reset_at: datetime | None = None, *, streamed: bool = False) -> QuotaCutEvidence:
    return QuotaCutEvidence("shared-model", "src_primary01", "Primary", reset_at=reset_at, stream_started=streamed)


def _waiting(state: str = "waiting") -> TurnSupplyFacts:
    return TurnSupplyFacts("codex", "shared-model", state, blockers=(
        TurnSupplyBlocker("Primary", "quota_exhausted", "src_primary01"),
    ))


EXHAUSTED = TurnOutcomeProjectionInput("exhausted", "final_supply_state", _waiting())
STREAMED = TurnOutcomeProjectionInput("failed_terminal", "streamed_fallback", None, stream_started=True)


@pytest.mark.parametrize("guard,projection,cut", [
    ("valid", EXHAUSTED, True),
    ("valid", STREAMED, True),
    ("quota_copy_without_evidence", replace(EXHAUSTED, quota_notice=QuotaNotice("Primary")), False),
    ("valid", replace(STREAMED, quota_notice=QuotaNotice("Primary")), True),
    ("action_required", replace(EXHAUSTED, supply_facts=_waiting("interrupted")), False),
    ("engine_down", produce_turn_outcome("turn.engine_down"), False),
    ("served", produce_turn_outcome("turn.served"), False),
    ("canceled", produce_turn_outcome("turn.canceled"), False),
    ("superseded", EXHAUSTED, False),
    ("peer_open", EXHAUSTED, False),
    ("ambiguous", EXHAUSTED, False),
    ("stopped", EXHAUSTED, False),
    ("closed", EXHAUSTED, True),
    ("backend_acknowledged", EXHAUSTED, True),
    ("wrong_backend", EXHAUSTED, False),
    ("direct_turn", EXHAUSTED, False),
    ("settled", EXHAUSTED, False),
])
def test_quota_cut_facts_require_the_current_exact_ending(tmp_path, guard, projection, cut):
    registry = _registry(tmp_path)
    attach = guard not in {"quota_copy_without_evidence"}
    registry.record_turn_outcome("turn-live", replace(projection, quota_cut=_evidence() if attach else None))
    if guard == "superseded":
        registry.begin_attempt("turn-live", source_id="src_backup01", resolved_model_id="shared-model",
                               channel="hub", via_mapping=False)
    elif guard == "peer_open":
        registry._traces["turn-live"].pending_attempts["peer"] = AttemptIdentity("src_backup01", "shared-model", "hub")
    elif guard == "ambiguous":
        registry._traces["turn-live"].ambiguous = True
    elif guard in {"stopped", "closed"}:
        registry.close_turn_admission(
            "turn-live", settled_by=SETTLED_BY_STOPPED if guard == "stopped" else SETTLED_BY_TERMINAL_RESULT,
        )
    elif guard == "backend_acknowledged":
        registry.fail_hub_attempt("turn-live", error_kind="provider_error", diagnostic="quota")
    elif guard == "settled":
        registry.settle("turn-live", settled_by=SETTLED_BY_TERMINAL_RESULT)
    facts = registry.quota_cut_facts(
        "turn-direct" if guard == "direct_turn" else "turn-live",
        backend="claude" if guard == "wrong_backend" else "codex",
    )
    assert (facts is not None) is cut
    if cut:
        assert (facts.source_id, facts.source_label, facts.requested_model) == ("src_primary01", "Primary", "shared-model")


@pytest.mark.parametrize("refusal,lifted", [
    (_outcome(RawOutcomeKind.HTTP_ERROR, status=429, source_id=TEAM), True),
    (_quota(TEAM), False),  # Nobody brings a quota back by pressing.
    (replace(_outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error", source_id=TEAM), retry_after="600",
             response_received_at=_received(), upstream_detail="Individual quota reached. Resets in 1h0m0s."), False),
])
async def test_his_press_asks_a_provider_that_rests_at_once_and_only_where_it_was_away(tmp_path, refusal, lifted):
    service, clock, models = configured_service(
        tmp_path, sources=[_source(TEAM, "Team")],
        outcomes=[refusal] * (2 if lifted else 1) + [_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=TEAM)])
    route = "codex", models["codex"]
    facts, _, _ = await _post_turn(service, models["codex"])
    assert facts is not None and facts.away is lifted
    asked = len(service.adapter.invocations)
    assert not await service.route_eligible_for_held_trial(*route)
    await service.try_away_route_now(*route)
    assert await service.route_eligible_for_held_trial(*route) is lifted
    if lifted:
        facts, _, _ = await _post_turn(service, models["codex"])
        assert facts is None
        assert len(service.adapter.invocations) == asked + 1


@pytest.mark.parametrize("quota_first", [True, False])
async def test_where_one_is_out_of_quota_and_one_only_away_it_waits_for_that_one(tmp_path, quota_first):
    away = replace(_outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error", source_id=TEAM),
                   response_received_at=RESET_RECEIVED, retry_after="180")
    used_up = _quota(BACKUP, error_code="usage_limit_reached", response_received_at=RESET_RECEIVED, quota_reset_advice="18000")
    order = [(BACKUP, "Backup", used_up), (TEAM, "Team", away)]
    order = order if quota_first else order[::-1]
    service, _clock, models = configured_service(
        tmp_path, sources=[_source(source, label) for source, label, _ in order], outcomes=[outcome for *_, outcome in order])
    facts, _, _ = await _post_turn(service, models["codex"])
    assert len(service.adapter.invocations) == 2
    assert facts is not None and (facts.source_label, facts.away, facts.reset_at) == ("Team", True, None)


async def test_his_press_lifts_the_rest_of_the_model_his_own_effort_goes_to(tmp_path):
    service, _clock, models = configured_service(tmp_path, sources=[_source(TEAM, "Team")], outcomes=[])
    asked = []

    async def route(backend, model, *, effort=None):
        asked.append((backend, model, effort))

    service._managed_recovery_route = route
    await service.try_away_route_now("codex", models["codex"], effort="xhigh")
    assert asked == [("codex", models["codex"], "xhigh")]


@pytest.mark.parametrize("backend", ["codex", "claude", "opencode", "vibey"])
@pytest.mark.parametrize("blocked", [False, True])  # Beside it one that needs the person: no wait follows then.
async def test_only_vibey_reads_why_it_ended_and_that_the_chat_waits(tmp_path, monkeypatch, backend, blocked):
    """OpenCode 1.19.6 looks through the whole body for "server_error" or "rate_limit" and then asks again five times."""
    sources = [_source(TEAM, "Team"), *([_source(BACKUP, "Backup")] if blocked else [])]
    service, _clock, models = configured_service(tmp_path, sources=sources, outcomes=[
        *([_outcome(RawOutcomeKind.HTTP_ERROR, status=503, source_id=TEAM)]),
        *([_outcome(RawOutcomeKind.HTTP_ERROR, status=401, source_id=BACKUP)] if blocked else []),
        *[_outcome(RawOutcomeKind.HTTP_ERROR, status=503, source_id=TEAM)] * 20,
    ])
    config = service.store.load()
    vibey = config.agents["vibey"]
    vibey.models = [ModelHubBackendModelConfig(id="menu-alias")]
    vibey.sources.order = [source.id for source in sources]
    vibey.routes["menu-alias"] = ModelHubRouteConfig(tuple(ModelHubRouteHopConfig(s.id, s.models[0].id) for s in sources))
    service.store.requested_models["vibey"] = "menu-alias"
    monkeypatch.setitem(lifecycle.BACKENDS, "vibey", ("messages", "anthropic"))
    async with gateway_client(service, backend, models.get(backend, "menu-alias")) as (gateway, client, url, headers):
        async with client.post(url, headers=headers, json={"model": "shared-model", "messages": []}) as response:
            body = await response.json()
        facts = gateway.correlation.quota_cut_facts(TURN, backend=backend)
    error = body["error"]
    assert error["code"] == ("mapping_target_unavailable" if blocked else "model_hub_recovery_exhausted"), body
    if backend in ("codex", "claude"):  # The other two tie a request to its Turn elsewhere.
        assert (facts is not None and facts.away) is not blocked
    extra = {key: value for key, value in error.items() if key not in ("type", "code", "message")}
    assert not blocked and backend == "vibey" and extra == {"cause": "server_error", "waits": True} or (
        "cause" not in extra and "waits" not in extra)


@pytest.mark.parametrize("supply,away,cut", [
    ("waiting", True, True), ("degraded", True, True), ("ok", True, True), ("interrupted", True, False),
    ("ok", False, False),
])
def test_the_short_rest_after_an_outage_may_be_over_when_the_request_gives_up(tmp_path, supply, away, cut):
    registry = _registry(tmp_path)
    registry.record_turn_outcome("turn-live", replace(
        EXHAUSTED, supply_facts=_waiting(supply), quota_cut=replace(_evidence(), away=away)))
    facts = registry.quota_cut_facts("turn-live", backend="codex")
    assert (facts is not None, facts is not None and facts.away) == (cut, cut)


@pytest.mark.parametrize("hours,kept", [(1, True), (-1, False), (None, False)])
def test_a_reset_is_reported_only_while_it_is_still_ahead(tmp_path, hours, kept):
    registry = _registry(tmp_path)
    reset_at = datetime.now(timezone.utc) + timedelta(hours=hours) if hours is not None else None
    registry.record_turn_outcome("turn-live", replace(EXHAUSTED, quota_cut=_evidence(reset_at)))
    assert registry.quota_cut_facts("turn-live", backend="codex").reset_at == (reset_at if kept else None)


@pytest.mark.parametrize("ending", ["launch_refusal", "native_attempt", "gateway_attempt", "engine_down"])
def test_every_later_ending_replaces_a_recorded_quota_cut(tmp_path, ending):
    registry = _registry(tmp_path)
    registry.record_turn_outcome("turn-live", replace(EXHAUSTED, quota_cut=_evidence()))
    assert registry.quota_cut_facts("turn-live", backend="codex") is not None
    if ending == "launch_refusal":
        registry.mark_no_candidate(
            backend="codex", process_scope="fixture", turn_id="turn-live", requested_model_id="shared-model",
            supply_state="interrupted",
        )
    elif ending == "native_attempt":
        registry.begin_native_attempt(
            backend="codex", process_scope="fixture", turn_id="turn-live", requested_model_id="shared-model",
            source_id="src_native01", resolved_model_id="shared-model", via_mapping=False,
        )
        registry.fail_native_attempt("turn-live", reason="quota_exhausted")
    elif ending == "gateway_attempt":
        registry.begin_attempt("turn-live", source_id="src_primary01", resolved_model_id="shared-model",
                               channel="hub", via_mapping=False)
        quota = _quota("src_primary01")
        registry.finish_attempt("turn-live", outcome=quota, decision=classify_outcome(quota))
    else:
        registry._terminalize_gateway_exit("turn-live", reason="engine_down", stream_started=False, force=True)
    assert registry.quota_cut_facts("turn-live", backend="codex") is None


@pytest.mark.parametrize("projection", [
    EXHAUSTED,
    replace(EXHAUSTED, supply_facts=_waiting("interrupted")),
    TurnOutcomeProjectionInput("no_candidate", "blocked_supply_state", _waiting()),
    STREAMED,
])
@pytest.mark.parametrize("output", [False, True])
def test_quota_evidence_leaves_the_outage_predicate_exactly_as_it_was(tmp_path, projection, output):
    answers = []
    for evidence in (None, _evidence()):
        registry = _registry(tmp_path)
        registry._traces["turn-live"].model_output_possible = output
        registry.record_turn_outcome("turn-live", replace(projection, quota_cut=evidence))
        answers.append(registry.unprocessed_route_failure_facts("turn-live", backend="codex"))
    assert answers[0] == answers[1]


def _raise(*_args, **_kwargs):
    raise RuntimeError("evidence fault")


COOLDOWN = ModelHubSourceStateConfig(
    status="cooldown", retry_at=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
    detail_key="models.source.cooldown.quota_exhausted",
)


async def _ending(tmp_path, monkeypatch, scenario: str, evidence: str):
    """One failed Turn's whole ending: wire, projection, provenance, Source state and attempts."""

    if evidence == "off":
        # No evidence at all: what the failure did before quota-cut facts existed.
        monkeypatch.setattr("core.handlers.model_hub.service.attempt_quota_cut", lambda *a, **k: None)
        monkeypatch.setattr("core.handlers.model_hub.service.blocked_quota_cut", lambda *a, **k: None)
    elif evidence == "producers_raise":
        monkeypatch.setattr("core.handlers.model_hub.service.attempt_quota_cut", _raise)
        monkeypatch.setattr("core.handlers.model_hub.service.blocked_quota_cut", _raise)
    else:  # The early callback, the final-write fence and the recorded-ending gate raise.
        monkeypatch.setattr(TurnCorrelationRegistry, "record_attempt_quota_cut", _raise)
        monkeypatch.setattr(TurnCorrelationRegistry, "_surfaced_by", staticmethod(_raise))
        monkeypatch.setattr("core.handlers.model_hub.provenance.is_quota_cut_ending", _raise)
    source = _source(TEAM, "Team")
    if scenario == "blocked":
        source.state = COOLDOWN
    service, clock, models = configured_service(
        tmp_path, sources=[source], outcomes=[_quota(TEAM)] if scenario == "pre_output" else [],
    )
    if scenario == "streamed":
        service.adapter.live_handles.append(
            LiveInvokeHandle(_quota(TEAM, http_status=200, stream_started=True), (STREAMED_QUOTA_CHUNK,)),
        )
    async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
        body = {"model": "shared-model", "stream": scenario == "streamed"}
        async with client.post(url, headers=headers, json=body) as response:
            wire = (response.status, await response.read())
        registry = gateway.correlation
        projection = registry.terminal_projection(TURN, backend="codex")
        facts = registry.quota_cut_facts(TURN, backend="codex")
        outage = registry.unprocessed_route_failure_facts(TURN, backend="codex")
        registry.settle(TURN, settled_by=SETTLED_BY_TERMINAL_RESULT, ts="2026-12-21T00:00:00+00:00")
    record = service.provenance.get(TURN)
    state = service.store.load().sources[0].state_for("shared-model")
    return (
        wire, replace(projection, quota_cut=None) if projection is not None else None, outage, record,
        (state.status, state.detail_key), list(service.adapter.invocations),
    ), facts


@pytest.mark.parametrize("scenario", ["pre_output", "streamed", "blocked"])
@pytest.mark.parametrize("fault", ["producers_raise", "registry_raises"])
async def test_a_fault_in_quota_cut_evidence_never_changes_how_the_failure_ends(tmp_path, monkeypatch, scenario, fault):
    with pytest.MonkeyPatch.context() as off:
        expected, _facts = await _ending(tmp_path / "off", off, scenario, "off")
    actual, facts = await _ending(tmp_path / "fault", monkeypatch, scenario, fault)
    assert facts is None
    assert actual == expected
