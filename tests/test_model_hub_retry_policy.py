"""Bounded recovery at the shared resolver and actual gateway HTTP boundary."""

from __future__ import annotations

import asyncio
import copy
import errno
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
from aiohttp import web
import pytest

from config.v2_config import ModelHubBackendModelConfig, ModelHubSourceStateConfig
from core.async_timeouts import timeout
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.classification import ResolutionDecision
from core.handlers.model_hub.provenance import render_turn_outcome_copy
from core.handlers.model_hub.retry import (
    RECOVERY_EXHAUSTED_CODE, RECOVERY_EXHAUSTED_MESSAGE, RecoveryPolicy, retry_after_deadline,
)
from core.handlers.model_hub.service import ModelHubError
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.test_model_hub_inference_wait import WIRE as INFERENCE_WIRE
from tests.test_model_hub_l3 import (
    NOW, InvokeHandle, _assert_valid, _canonicalize_fixed_test_routes, _outcome, _service, _source,
)
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.client import EngineClient, EngineConnection
from vibe.model_hub_runtime.lifecycle import NextTry
from vibe.model_hub_runtime.state import EngineStateStore
from vibe.model_hub_runtime.supervisor import EngineUnavailableError


# The inference-deadline fixtures deliberately exercise permissive responses.
# Recovery additionally needs recognized terminal envelopes.
WIRE = {
    **INFERENCE_WIRE,
    "openai_responses": (*INFERENCE_WIRE["openai_responses"][:3],
        b'{"object":"response","status":"completed","output":[{"content":[{"type":"output_text","text":"ok"}]}]}'),
    "openai_chat": (*INFERENCE_WIRE["openai_chat"][:3],
        b'{"object":"chat.completion","choices":[{"message":{"role":"assistant","content":"ok"}}]}'),
}


class Clock:
    def __init__(self):
        self.elapsed = 0.0
        self.offset = 0.0
        self.delays = []

    def now(self):
        return NOW + timedelta(seconds=self.elapsed + self.offset)

    def advance(self, seconds):
        self.elapsed += seconds

    async def sleep(self, seconds):
        self.delays.append(seconds)
        self.advance(seconds)
        await asyncio.sleep(0)

    def policy(self):
        return RecoveryPolicy(
            now=self.now, monotonic=lambda: self.elapsed,
            jitter=lambda low, high: low, sleep=self.sleep,
        )


def clock_service(tmp_path, *, sources=None, outcomes=None):
    clock = Clock()
    service = _service(
        tmp_path, sources=sources or [_source("src_recovery01", "Recovering")],
        outcomes=outcomes,
    )
    service.now = clock.now
    service.recovery = clock.policy()
    # Keep the exact common fixture route as a real catalog model so health
    # persistence validates the same shape used by the inference tests.
    for backend in ("claude", "codex"):
        service.store.config.agents[backend].models.append(
            ModelHubBackendModelConfig(id="shared-model", origin="manual"),
        )
    return service, clock


async def fail(service, source, reason="network", *, generation=None, outcome=None, model_id="shared-model"):
    generation = generation if generation is not None else service._reserve_settlement_generation(source.id, model_id=model_id)
    return await service._settle_fallback_source(
        source, ResolutionDecision("fallback", reason=reason),
        backend="codex", model_id=model_id, settlement_generation=generation, outcome=outcome,
    )


@pytest.mark.parametrize("reason,delays", [
    ("network", [1, 2, 4, 8, 16, 30, 30]),
    ("server_error", [30, 60, 120, 120]),
    ("rate_limited", [60, 120, 240, 300, 300]),
    ("quota_exhausted", [300, 300]),
])
def test_shared_streak_counts_attempts_and_caps_positive_jitter(tmp_path, reason, delays):
    async def run():
        service, clock = clock_service(tmp_path)
        source = service.store.load().sources[0]
        before = copy.deepcopy(service.store.load().to_payload())
        for expected in delays:
            await fail(service, source, reason)
            annotation = service.recovery.annotations(service.store.load())[source.id, "shared-model"]
            assert (datetime.fromisoformat(annotation.retry_at) - clock.now()).total_seconds() == expected
            clock.advance(expected)
        if reason == "network":
            assert service.store.load().to_payload() == before
        service.recovery.jitter = lambda low, high: high
        service.recovery._sources.clear()
        if reason != "network":
            source = service.store.load().sources[0]
            source.state = ModelHubSourceStateConfig(status="standby")
        await fail(service, source, reason)
        annotation = service.recovery.annotations(service.store.load())[source.id, "shared-model"]
        assert (datetime.fromisoformat(annotation.retry_at) - clock.now()).total_seconds() == min(delays[0] * 1.2, delays[-1])
    asyncio.run(run())


@pytest.mark.parametrize("value", [None, "", "-1", "+1", "1.5", "NaN", "x" * 129, "４", "9" * 128, "Wed, 01 Jan 2020 00:00:00 GMT"])
def test_invalid_advice_cannot_replace_local_policy(value):
    assert retry_after_deadline(value, NOW) is None


def test_retry_after_uses_response_receipt_and_keeps_long_upstream_advice(tmp_path):
    async def run():
        service, clock = clock_service(tmp_path)
        source = service.store.load().sources[0]
        for advice in ("300", format_datetime(NOW + timedelta(seconds=300), usegmt=True)):
            service.recovery._sources.clear()
            clock.elapsed = 20
            outcome = SimpleNamespace(retry_after=advice, response_received_at=NOW, stream_started=False)
            await fail(service, source, "server_error", outcome=outcome)
            assert service.recovery.annotations(service.store.load())[source.id, "shared-model"].retry_at == (NOW + timedelta(seconds=300)).isoformat()
            with pytest.raises(ModelHubError):
                await service.resolve_with_recovery(
                    backend="codex", model_id="shared-model", request={}, supply_channel="hub",
                )
            assert clock.delays == []
            assert service.adapter.invocations == []
    asyncio.run(run())



GMAIL, RELAY = "src_primary01", "src_backup001"
CUT = _outcome(RawOutcomeKind.NETWORK_ERROR, source_id=GMAIL)
LACKS_IT = replace(
    _outcome(RawOutcomeKind.HTTP_ERROR, status=404, code="not_found_error", source_id=RELAY),
    upstream_detail='Model "shared-model" is not supported by any configured account in this group',
)
SERVED = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=GMAIL)


def _two_sources(tmp_path, outcomes, order=(GMAIL, RELAY)):
    names = {GMAIL: "Gmail", RELAY: "Relay"}
    service, clock = clock_service(tmp_path, sources=[_source(each, names[each]) for each in order], outcomes=outcomes)
    asked = lambda: [each[0] for each in service.adapter.invocations]  # noqa: E731
    return service, clock, asked


async def _ask(service):
    return await service.resolve_with_recovery(backend="codex", model_id="shared-model", request={})


@pytest.mark.asyncio
async def test_a_source_without_the_model_does_not_end_a_request_whose_first_source_only_stumbled(tmp_path):
    """2026-12-30 22:38: a network fault on the first Source, "not supported by any account" on the second, a dead chat."""
    service, clock, asked = _two_sources(tmp_path, [CUT, LACKS_IT, CUT, SERVED])
    before = service.store.load().to_payload()
    assert (await _ask(service)).source_id == GMAIL
    assert asked() == [GMAIL, RELAY, GMAIL, GMAIL]  # The second one is not asked again for this request.
    assert clock.delays == [1, 2]
    assert service.store.load().to_payload() == before


USED_UP = replace(
    _outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="usage_limit_reached", source_id=GMAIL),
    retry_after="480000", response_received_at=NOW,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "said"), [
    (CUT, "This request could not complete: Gmail is temporarily unavailable for model shared-model, and no backup is usable. "
          "Automatic recovery has ended. You can retry later or choose another model."),
    (USED_UP, "Gmail quota used up."),
])
@pytest.mark.parametrize("order", [(GMAIL, RELAY), (RELAY, GMAIL)])
async def test_what_the_person_reads_when_the_other_source_does_not_come_back(tmp_path, order, failure, said):
    """The Source that could serve is named, not the request blamed and not the Source that has no such model."""
    outcomes = [failure] * 20
    outcomes.insert(order.index(RELAY), LACKS_IT)
    service, _clock, asked = _two_sources(tmp_path, outcomes, order=order)
    with pytest.raises(ModelHubError) as raised:
        await _ask(service)
    assert raised.value.code == RECOVERY_EXHAUSTED_CODE and asked().count(RELAY) == 1
    assert render_turn_outcome_copy(raised.value.turn_outcome, "en") == said
    cut = raised.value.turn_outcome.quota_cut  # What lets a held Session go on by itself when that Source is back.
    assert (cut.source_id, cut.away) == (GMAIL, failure is CUT)


@pytest.mark.asyncio
async def test_nobody_waits_for_a_source_that_has_no_such_model(tmp_path):
    """Another request has put it to rest meanwhile. Its return would not help this one."""
    service, clock, asked = _two_sources(tmp_path, [LACKS_IT], order=(RELAY,))
    settle = service._settle_fallback_source

    async def rested_by_another(source, decision, **kwargs):
        settled = await settle(source, decision, **kwargs)
        rest = ResolutionDecision("fallback", reason="server_error")
        await settle(source, rest, backend="codex", model_id="shared-model",
                     settlement_generation=service._reserve_settlement_generation(source.id, model_id="shared-model"))
        return settled

    service._settle_fallback_source = rested_by_another
    with pytest.raises(ModelHubError):
        await _ask(service)
    assert asked() == [RELAY] and clock.delays == []


@pytest.mark.asyncio
async def test_a_source_that_lately_lacked_the_model_is_asked_last_for_a_while(tmp_path):
    served = replace(SERVED, source_id=GMAIL)
    service, clock, asked = _two_sources(tmp_path, [LACKS_IT, served, served, LACKS_IT, served], order=(RELAY, GMAIL))
    for wait, expected in ((0, [RELAY, GMAIL]), (299, [GMAIL]), (1, [RELAY, GMAIL])):
        clock.advance(wait)
        service.adapter.invocations.clear()
        assert (await _ask(service)).source_id == GMAIL
        assert asked() == expected


@pytest.mark.asyncio
async def test_a_model_the_engine_has_not_registered_yet_keeps_its_place(tmp_path):
    unregistered = replace(LACKS_IT, http_status=400, error_code=None, upstream_detail=None, local_model_unregistered=True)
    service, _clock, asked = _two_sources(tmp_path, [unregistered, SERVED, replace(SERVED, source_id=RELAY)], order=(RELAY, GMAIL))
    await _ask(service)
    await _ask(service)
    assert asked() == [RELAY, GMAIL, RELAY]


@pytest.mark.asyncio
@pytest.mark.parametrize("comes", [True, False])
async def test_a_sign_in_that_is_slow_after_a_start_is_waited_for_and_not_called_a_missing_model(tmp_path, comes):
    """2027-01-03 00:57: for 95 seconds after its start the engine did not offer one subscription's model. Whoever has only
    that one read "does not offer it, choose another model", and the chat had ended."""
    starting = replace(LACKS_IT, http_status=400, error_code=None, upstream_detail=None,
                       local_model_unregistered=True, engine_still_starting=True)
    service, clock, asked = _two_sources(
        tmp_path, [starting] * (4 if comes else 30) + [replace(SERVED, source_id=RELAY)], order=(RELAY,))
    if comes:
        assert (await _ask(service)).source_id == RELAY and len(asked()) == 5
        return
    with pytest.raises(ModelHubError) as raised:
        await _ask(service)
    assert raised.value.code == RECOVERY_EXHAUSTED_CODE and sum(clock.delays) >= 60
    cut = raised.value.turn_outcome.quota_cut  # The chat then waits and goes on by itself (avibe#7796).
    assert (cut.source_id, cut.away) == (RELAY, True)


@pytest.mark.asyncio
async def test_a_source_without_the_model_and_no_other_says_so_at_once(tmp_path):
    service, clock, _asked = _two_sources(tmp_path, [LACKS_IT], order=(RELAY,))
    with pytest.raises(ModelHubError) as raised:
        await _ask(service)
    assert raised.value.code == "model_unavailable" and clock.delays == []
    assert render_turn_outcome_copy(raised.value.turn_outcome, "en") == "Relay does not offer shared-model right now. Choose another model."


def test_retry_after_ms_reaches_recovery_as_fractional_seconds(tmp_path):
    async def run():
        service, clock = clock_service(tmp_path)
        source = service.store.load().sources[0]
        outcome = SimpleNamespace(
            retry_after=None,
            retry_after_ms=1500,
            response_received_at=NOW,
            stream_started=False,
        )
        await fail(service, source, "network", outcome=outcome)
        retry_at = service.recovery.annotations(service.store.load())[source.id, "shared-model"].retry_at
        assert retry_at == (NOW + timedelta(milliseconds=1500)).isoformat()

    asyncio.run(run())

    async def run():
        service, clock = clock_service(tmp_path)
        source = service.store.load().sources[0]
        await fail(service, source)
        clock.offset = -3600
        hop = service.agent_chain("codex", "shared-model")["chain"][0]
        assert (datetime.fromisoformat(hop["retry_at"]) - clock.now()).total_seconds() == 1
        clock.advance(1)
        assert service.agent_chain("codex", "shared-model")["chain"][0]["recovery"] == "eligible"
        assert service.store.load().sources[0].state.status == "standby"
        assert not any(event["kind"] == "recover" for event in service.events.list())
    asyncio.run(run())


@pytest.mark.parametrize("blocker", ["none", "cooldown", "needs_action", "error", "retired", "missing"])
def test_live_network_overlay_preserves_stronger_blockers(tmp_path, blocker):
    async def run():
        service, clock = clock_service(tmp_path)
        source = service.store.load().sources[0]
        await fail(service, source)
        if blocker in {"cooldown", "needs_action", "error"}:
            source.state = ModelHubSourceStateConfig(
                status=blocker,
                retry_at=(clock.now() + timedelta(seconds=60)).isoformat() if blocker == "cooldown" else None,
                detail_key={
                    "cooldown": "models.source.cooldown.rate_limited",
                    "needs_action": "models.source.needs_action.credential_revoked",
                    "error": "models.source.error.unclassified",
                }[blocker],
            )
        if blocker == "retired":
            source.models[0].retired = True
        if blocker == "missing":
            service.store.config.sources = []
        chain = service.agent_chain("codex", "shared-model")
        _assert_valid("agent-chain.schema.json", chain)
        hop = chain["chain"][0]
        assert not hop["runnable"]
        assert hop["health"] == {
            "none": "backoff", "cooldown": "cooldown", "retired": "healthy",
            "missing": "error", "needs_action": "needs_action", "error": "error",
        }[blocker]
        assert chain["supply_state"] == ("waiting" if blocker in {"none", "cooldown"} else "interrupted")
        agents = {agent["backend"]: agent for agent in service.list_agents()}
        assert agents["codex"]["supply_status"] == chain["supply_state"]
    asyncio.run(run())


def test_stale_duplicate_settlement_and_replacement_cannot_advance_or_unlock(tmp_path):
    async def run():
        service, clock = clock_service(tmp_path)
        source = service.store.load().sources[0]
        first = service._reserve_settlement_generation(source.id)
        await fail(service, source, generation=first)
        await fail(service, source, generation=first)
        assert service.recovery._sources[source.id, "shared-model"].failures == 1
        clock.advance(1)
        second = service._reserve_settlement_generation(source.id)
        assert service.recovery.claim(source, "shared-model", second)
        service.recovery.release(source.id, "shared-model", first)
        assert service.recovery._sources[source.id, "shared-model"].owner == second
        await fail(service, source, generation=first)
        assert service.recovery._sources[source.id, "shared-model"].owner == second
        old = copy.deepcopy(source)
        source.credential_ref = "cred_replaced"
        assert service.recovery.annotations(service.store.load()) == {}
        await fail(service, old, generation=second)
        assert service.recovery.annotations(service.store.load()) == {}
        assert source.state.status == "standby"
    asyncio.run(run())


def test_fallback_success_does_not_clear_primary_and_eligibility_is_not_recovery(tmp_path):
    async def run():
        first, second = _source("src_primary01", "Primary"), _source("src_backup001", "Backup")
        service, clock = clock_service(tmp_path, sources=[first, second], outcomes=[
            _outcome(RawOutcomeKind.NETWORK_ERROR, source_id=first.id),
            _outcome(RawOutcomeKind.SUCCESS, source_id=second.id, stream_started=True),
        ])
        result = await service.resolve_with_recovery(backend="codex", model_id="shared-model", request={})
        assert result.source_id == second.id
        assert clock.delays == []
        assert (first.id, "shared-model") in service.recovery._sources
        assert not any(event["kind"] == "recover" for event in service.events.list())
    asyncio.run(run())


@pytest.mark.parametrize(("advice", "waited"), [("120", []), ("119", [118.95])], ids=["at-the-window-end", "inside"])
def test_a_retry_the_window_cannot_admit_ends_the_request_at_once(tmp_path, advice, waited):
    """MH-RETRY-WINDOW-001: the window opens at the refusal, after the response its Retry-After counts from, so advice
    equal to the window lands just inside it. Waiting for it would end the window as the retry fell due, with no
    retry; the request ends at once instead, keeping the cooldown. Advice a second shorter is waited for and tried."""

    async def run():
        refused = replace(
            _outcome(RawOutcomeKind.HTTP_ERROR, status=429, source_id="src_recovery01"),
            retry_after=advice, response_received_at=NOW - timedelta(seconds=0.05),
        )
        service, clock = clock_service(tmp_path, outcomes=[
            refused, _outcome(RawOutcomeKind.SUCCESS, source_id="src_recovery01", stream_started=True),
        ])

        async def late_sleep(seconds):
            # A real wake lands after its timer: the loop, then the lock, before the attempt is admitted.
            await clock.sleep(seconds)
            clock.advance(0.1)

        service.recovery.sleep = late_sleep
        if waited:
            result = await service.resolve_with_recovery(backend="codex", model_id="shared-model", request={})
            assert result.source_id == "src_recovery01"
        else:
            with pytest.raises(ModelHubError) as raised:
                await service.resolve_with_recovery(backend="codex", model_id="shared-model", request={})
            assert raised.value.code == RECOVERY_EXHAUSTED_CODE
        assert clock.delays == pytest.approx(waited)
        assert len(service.adapter.invocations) == 1 + len(waited)
    asyncio.run(run())


def test_one_window_covers_all_fallback_passes_without_replaying_after_output(tmp_path):
    """MH-RETRY-WINDOW-001: admission shares one clock across failed attempts."""
    async def run():
        service, clock = clock_service(tmp_path, outcomes=[
            _outcome(RawOutcomeKind.NETWORK_ERROR, source_id="src_recovery01")
            for _ in range(20)
        ])
        snapshots = []
        with pytest.raises(ModelHubError):
            await service.resolve_with_recovery(
                backend="codex", model_id="shared-model", request={}, recovery_observer=snapshots.append,
            )
        assert clock.delays == [1, 2, 4, 8, 16, 30, 30]
        assert len(service.adapter.invocations) == 8
        assert clock.elapsed == 91
        assert snapshots[-1] is None
        assert {snapshot["window_end"] for snapshot in snapshots if snapshot} == {(NOW + timedelta(seconds=120)).isoformat()}
        assert {snapshot["started_at"] for snapshot in snapshots if snapshot} == {NOW.isoformat()}
    asyncio.run(run())


@pytest.mark.parametrize("action_sibling", [None, "before", "after"])
@pytest.mark.parametrize("backend", ["codex", "claude", "opencode"])
def test_startup_passes_temporary_hub_supply_without_spending_another_window(tmp_path, backend, action_sibling):
    async def run():
        cooling = _source("src_recovery01", "Recovering")
        sources = [cooling]
        if action_sibling is not None:
            action = _source("src_backup001", "Backup")
            action.state = ModelHubSourceStateConfig(
                status="needs_action", detail_key="models.source.needs_action.credential_revoked",
            )
            sources = [action, cooling] if action_sibling == "before" else [cooling, action]
        service, clock = clock_service(tmp_path, sources=sources)
        models = _canonicalize_fixed_test_routes(service)
        source = next(item for item in service.store.load().sources if item.id == cooling.id)
        await fail(service, source)
        gateway = ModelHubTurnGateway(service)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway, overlay_path=tmp_path / "overlay.json")
        try:
            model = models.get(backend, "shared-model")
            launch = await router.resolve(backend, model, process_scope="/repo", turn_id="turn_startup")
            assert launch.channel == "hub" and launch.source_id == source.id
            if backend == "opencode":
                overlay = await router.prepare_opencode_overlay()
                assert "shared-model" in overlay.available_identifiers
            assert clock.delays == []
            assert service.adapter.invocations == []
            assert gateway.correlation.recovery_snapshot("turn_startup") == []
        finally:
            await gateway.close()
    asyncio.run(run())


@pytest.mark.parametrize("protocol", WIRE)
@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("streaming,verified,empty", [
    (False, True, False), (True, True, False), (False, False, False),
    (False, True, True), (True, True, True),
])
def test_real_gateway_retries_preoutput_then_preserves_one_response(tmp_path, protocol, streaming, verified, empty, listed):
    """MH-RETRY-RECOVERY-001 / D8: real loopback evidence, never timer-based recovery."""

    async def run():
        calls = []
        metadata, output, terminal, buffered = WIRE[protocol]
        if not verified:
            buffered = b'{"unknown":"permissive compatibility response"}'
        if empty:
            output = b""
            buffered = {
                "openai_responses": b'{"object":"response","status":"completed","output":[]}',
                "openai_chat": b'{"object":"chat.completion","choices":[]}',
                "anthropic": b'{"type":"message","content":[]}',
            }[protocol]

        async def respond(request):
            calls.append(await request.json())
            if len(calls) <= 2:
                return web.json_response({"error": {"type": "server_error"}}, status=503)
            # An admitted recovery attempt may think beyond the 120s window.
            clock.advance(121)
            return web.Response(
                body=metadata + output + terminal if streaming else buffered,
                content_type="text/event-stream" if streaming else "application/json",
            )

        app = web.Application()
        app.router.add_post("/{path:.*}", respond)
        runner = web.AppRunner(app, handler_cancellation=True)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        backend, endpoint = {
            "openai_responses": ("codex", "responses"),
            "openai_chat": ("opencode", "chat/completions"),
            "anthropic": ("claude", "messages"),
        }[protocol]
        source = _source("src_loopback01", "Loopback", protocol=protocol, vendor="anthropic" if backend == "claude" else "openai")
        state = EngineStateStore(tmp_path / "engine")
        source.credential_ref = state.store_api_key("fixture-key", vendor=source.vendor, protocol=protocol)
        service, clock = clock_service(tmp_path, sources=[source])
        models = _canonicalize_fixed_test_routes(service)
        if not listed:
            source.models = []
        state.sync_sources(service._bindings(service.store.load()))
        client = EngineClient(
            EngineConnection(f"http://127.0.0.1:{runner.addresses[0][1]}", "fixture-management", "fixture-gateway"),
            timeout=0.1,
        )
        adapter = CLIProxyEngineAdapter(supervisor=SimpleNamespace(client=lambda: client), state_store=state)
        adapter.ensure_installed = service.adapter.ensure_installed
        service.adapter = adapter
        service._engine_synced = True
        gateway = ModelHubTurnGateway(service)
        base_url, token = await gateway.endpoint(
            backend, process_scope="/repo", turn_id="turn_recovered",
            requested_model_id=models.get(backend, "shared-model"),
            resolved_model_id="shared-model", source_id=source.id,
        )
        try:
            async with aiohttp.ClientSession(trust_env=False) as downstream:
                async with downstream.post(
                    f"{base_url}/v1/{endpoint}",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": "shared-model", "stream": streaming},
                ) as response:
                    assert response.status == (200 if listed else 400)
                    body = await response.read()
                    if listed:
                        assert body == (metadata + output + terminal if streaming else buffered)
                    else:
                        assert "Retry-After" not in response.headers
                        assert body
            assert len(calls) == (3 if listed else 1)
            assert all(call == calls[0] for call in calls)
            assert clock.delays == ([30, 60] if listed else [])
            if not listed:
                assert clock.elapsed == 0
                assert service.store.load().sources[0].state.status == "standby"
                assert service.events.list() == []
                assert service.recovery.annotations(service.store.load()) == {}
            assert adapter._active_transports == 0
            assert gateway.correlation.recovery_snapshot("turn_recovered") == []
            assert ((source.id, "shared-model") not in service.recovery._sources) is (verified or not listed)
            assert sum(event["kind"] == "recover" for event in service.events.list()) == int(verified and listed)
        finally:
            await gateway.close()
            await runner.cleanup()
    asyncio.run(run())


@pytest.mark.parametrize("protocol", WIRE)
@pytest.mark.parametrize("ending", ["cancel_owner", "slow_owner"])
def test_real_gateway_has_one_half_open_owner_and_interruptible_waiters(tmp_path, protocol, ending):
    """MH-RETRY-CONCURRENCY-001: real HTTP owners and waiters release only their slot."""
    async def run():
        connected, release, owner_closed, waiting = (asyncio.Event() for _ in range(4))
        calls = []
        buffered = WIRE[protocol][3]

        async def respond(request):
            calls.append(await request.json())
            if len(calls) == 1:
                connected.set()
                try:
                    await release.wait()
                finally:
                    owner_closed.set()
            return web.Response(body=buffered, content_type="application/json")

        app = web.Application()
        app.router.add_post("/{path:.*}", respond)
        runner = web.AppRunner(app, handler_cancellation=True)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        backend, endpoint = {
            "openai_responses": ("codex", "responses"),
            "openai_chat": ("opencode", "chat/completions"),
            "anthropic": ("claude", "messages"),
        }[protocol]
        source = _source("src_concurrent1", "Concurrent", protocol=protocol)
        state = EngineStateStore(tmp_path / "engine")
        source.credential_ref = state.store_api_key("fixture-key", vendor=source.vendor, protocol=protocol)
        service, clock = clock_service(tmp_path, sources=[source])
        models = _canonicalize_fixed_test_routes(service)
        await fail(service, source)
        clock.advance(1)
        state.sync_sources(service._bindings(service.store.load()))
        client = EngineClient(
            EngineConnection(f"http://127.0.0.1:{runner.addresses[0][1]}", "fixture-management", "fixture-gateway"),
            timeout=0.1,
        )
        adapter = CLIProxyEngineAdapter(supervisor=SimpleNamespace(client=lambda: client), state_store=state)
        adapter.ensure_installed = service.adapter.ensure_installed
        service.adapter = adapter
        service._engine_synced = True

        async def wait_until_changed(delay):
            waiting.set()
            await asyncio.Future()

        service.recovery.sleep = wait_until_changed
        gateway = ModelHubTurnGateway(service)
        model = models.get(backend, "shared-model")
        base_url, first_token = await gateway.endpoint(
            backend, process_scope="owner", turn_id="turn_owner",
            requested_model_id=model, resolved_model_id="shared-model", source_id=source.id,
        )
        _, second_token = await gateway.endpoint(
            backend, process_scope="waiter", turn_id="turn_waiter",
            requested_model_id=model, resolved_model_id="shared-model", source_id=source.id,
        )
        tasks = []
        try:
            async with aiohttp.ClientSession(trust_env=False) as downstream:
                def post(token):
                    return asyncio.create_task(downstream.post(
                        f"{base_url}/v1/{endpoint}",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"model": "shared-model", "stream": False},
                    ))

                owner = post(first_token)
                tasks.append(owner)
                await asyncio.wait_for(connected.wait(), 2)
                generation = service.recovery._sources[source.id, "shared-model"].owner
                assert generation is not None
                waiter = post(second_token)
                tasks.append(waiter)
                await asyncio.wait_for(waiting.wait(), 2)
                assert len(calls) == 1 and not waiter.done()
                chain = service.agent_chain(backend, model)
                assert chain["chain"][0]["recovery"] == "in_flight"
                assert chain["chain"][0]["runnable"] is False
                assert chain["supply_state"] == "waiting"
                _assert_valid("agent-chain.schema.json", chain)
                snapshot = gateway.correlation.recovery_snapshot("turn_waiter")
                if backend == "opencode":
                    # Shared-server requests have no exact Turn owner yet.
                    assert snapshot == []
                else:
                    assert len(snapshot) == 1 and snapshot[0]["phase"] == "waiting"
                if ending == "cancel_owner":
                    owner.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await owner
                    await asyncio.wait_for(owner_closed.wait(), 2)
                    response = await asyncio.wait_for(waiter, 2)
                    assert response.status == 200 and await response.read() == buffered
                    assert len(calls) == 2
                else:
                    clock.advance(121)
                    service.recovery.notify()
                    response = await asyncio.wait_for(waiter, 2)
                    assert response.status == (400 if backend == "codex" else 424)
                    assert "Retry-After" not in response.headers
                    assert await response.json() == {
                        "type": "error",
                        "error": {
                            "type": RECOVERY_EXHAUSTED_CODE,
                            "code": RECOVERY_EXHAUSTED_CODE,
                            "message": RECOVERY_EXHAUSTED_MESSAGE,
                            # The failure this request waited out names the ending, not the request.
                        },
                    }
                    assert len(calls) == 1 and not owner.done()
                    assert service.recovery._sources[source.id, "shared-model"].owner == generation
                    release.set()
                    response = await asyncio.wait_for(owner, 2)
                    assert response.status == 200 and await response.read() == buffered
                await gateway._drain_turn_requests("turn_owner")
                await gateway._drain_turn_requests("turn_waiter")
                assert adapter._active_transports == 0
                assert (source.id, "shared-model") not in service.recovery._sources
                assert gateway.correlation.recovery_snapshot("turn_waiter") == []
                assert sum(event["kind"] == "recover" for event in service.events.list()) == 1
        finally:
            release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await gateway.close()
            await runner.cleanup()
    asyncio.run(run())


def test_permissive_success_releases_admission_without_verified_recovery(tmp_path):
    async def run():
        service, clock = clock_service(tmp_path, outcomes=[
            _outcome(RawOutcomeKind.SUCCESS, source_id="src_recovery01", stream_started=True),
        ])
        source = service.store.load().sources[0]
        source.verification_pending = "vp_fixture"
        await fail(service, source)
        clock.advance(1)
        result = await service.resolve_with_recovery(backend="codex", model_id="shared-model", request={})
        assert result.outcome.kind is RawOutcomeKind.SUCCESS
        entry = service.recovery._sources[source.id, "shared-model"]
        assert entry.owner is None and entry.failures == 1
        assert service.agent_chain("codex", "shared-model")["chain"][0]["recovery"] == "eligible"
        assert not any(event["kind"] == "recover" for event in service.events.list())
    asyncio.run(run())


@pytest.mark.parametrize("action_first", [False, True])
def test_draft_preview_does_not_clear_live_health_and_mixed_chain_waits_for_the_healing_hop(
    tmp_path, action_first,
):
    """MH-RETRY-MIXED-001: an action owed elsewhere cannot end the wait for a healing hop."""
    async def run():
        cooling, action = _source("src_primary01", "Primary"), _source("src_backup001", "Backup")
        service, clock = clock_service(
            tmp_path,
            sources=[action, cooling] if action_first else [cooling, action],
            outcomes=[_outcome(RawOutcomeKind.SUCCESS, source_id=cooling.id, stream_started=True)],
        )
        await fail(service, cooling)
        draft = copy.deepcopy(service.store.load())
        draft.sources[1 if action_first else 0].credential_ref = "cred_draft"
        assert (cooling.id, "shared-model") not in service.recovery_annotations(draft)
        assert (cooling.id, "shared-model") in service.recovery_annotations(service.store.load())
        action.state = ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.credential_revoked",
        )
        assert service.agent_chain("codex", "shared-model")["supply_state"] == "interrupted"
        result = await service.resolve_with_recovery(backend="codex", model_id="shared-model", request={})
        assert result.source_id == cooling.id and result.outcome.kind is RawOutcomeKind.SUCCESS
        assert clock.delays == [1]
        assert [source_id for source_id, *_ in service.adapter.invocations] == [cooling.id]
    asyncio.run(run())


def test_a_request_that_attempted_keeps_exhausted_after_a_peer_takes_the_slot(tmp_path):
    """MH-RETRY-PROVENANCE-001: attempts from an earlier walk are still this request's own."""
    async def run():
        service, clock = clock_service(tmp_path, outcomes=[
            _outcome(RawOutcomeKind.HTTP_ERROR, source_id="src_recovery01", status=500, code="server_error"),
        ])
        source_id = service.store.load().sources[0].id
        wait_for_eligibility = service.recovery.sleep

        async def a_peer_claims_on_eligibility(seconds):
            await wait_for_eligibility(seconds)
            # A concurrent request wins the half-open slot and keeps it.
            source = next(item for item in service.store.load().sources if item.id == source_id)
            service.recovery.claim(source, "shared-model", service._reserve_settlement_generation(source_id))

        service.recovery.sleep = a_peer_claims_on_eligibility
        with pytest.raises(ModelHubError) as ended:
            await service.resolve_with_recovery(backend="codex", model_id="shared-model", request={})
        assert ended.value.code == RECOVERY_EXHAUSTED_CODE
        assert ended.value.turn_outcome.outcome == "exhausted"
        assert len(service.adapter.invocations) == 1
    asyncio.run(run())


@pytest.mark.parametrize("read", ["agent_chain", "agent_chains", "get_agent_sources", "list_agents"])
def test_public_live_reads_capture_config_and_health_once(tmp_path, read):
    async def run():
        service, _clock = clock_service(tmp_path)
        await fail(service, service.store.load().sources[0])
        counts = {"config": 0, "health": 0}
        load, annotations = service.store.load, service.recovery.annotations

        def capture_config():
            counts["config"] += 1
            return load()

        def capture_health(config):
            counts["health"] += 1
            return annotations(config)

        service.store.load = capture_config
        service.recovery.annotations = capture_health
        args = {
            "agent_chain": ("codex", "shared-model"),
            "agent_chains": ("codex",),
            "get_agent_sources": ("codex",),
            "list_agents": (),
        }[read]
        result = getattr(service, read)(*args)
        assert result
        assert counts == {"config": 1, "health": 1}
    asyncio.run(run())


def test_half_open_projection_cannot_hide_action_or_native_blockers(tmp_path):
    async def run():
        service, clock = clock_service(tmp_path)
        source = service.store.load().sources[0]
        await fail(service, source)
        clock.advance(1)
        generation = service._reserve_settlement_generation(source.id)
        assert service.recovery.claim(source, "shared-model", generation)
        chain = service.agent_chain("codex", "shared-model")
        assert chain["chain"][0]["recovery"] == "in_flight"
        _assert_valid("agent-chain.schema.json", chain)
        for mutation in [
            {"runnable": True},
            {"health": "needs_action", "reason": "models.source.needs_action.credential_revoked"},
            {"reason": "source_missing"},
            {"channel": "native_cli", "reason": "native_cli_unavailable"},
            {"recovery": "eligible"},
        ]:
            invalid = copy.deepcopy(chain)
            invalid["chain"][0].update(mutation)
            with pytest.raises(AssertionError):
                _assert_valid("agent-chain.schema.json", invalid)
        source.state = ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.credential_revoked",
        )
        blocked = service.agent_chain("codex", "shared-model")
        assert "recovery" not in blocked["chain"][0]
        assert blocked["supply_state"] == "interrupted"
        _assert_valid("agent-chain.schema.json", blocked)
        for phase in ("eligible", "in_flight"):
            blocked["chain"][0]["recovery"] = phase
            with pytest.raises(AssertionError):
                _assert_valid("agent-chain.schema.json", blocked)
    asyncio.run(run())


def _new_machine(tmp_path, *, arrives_after):
    """No engine and no net; the engine can be fetched after ``arrives_after`` attempts. Nothing else is made up."""
    service, clock = clock_service(tmp_path, outcomes=[
        _outcome(RawOutcomeKind.SUCCESS, status=200, source_id="src_recovery01") for _ in range(2)
    ])
    attempts, installed = [], service.adapter.status

    async def status():
        return replace(await installed(), installed_version=None if len(attempts) <= arrives_after else "test")

    async def ensure_installed(**_kwargs):
        attempts.append(clock.now())
        if len(attempts) <= arrives_after:
            raise EngineUnavailableError("models.engine.install_failed", reason=(
                "model_hub_engine_install_already_running" if len(attempts) == 1 else "model_hub_engine_archive_download_failed"
            ))

    service.adapter.status, service.adapter.ensure_installed = status, ensure_installed
    service._engine_synced = True  # He added his provider before the engine was here.

    def ask(seen):
        return asyncio.create_task(service.resolve_with_recovery(
            backend="codex", model_id="shared-model", request={}, recovery_observer=seen.append,
        ))
    return service, clock, attempts, ask


async def _told(seen):
    async with timeout(5):
        while not seen:
            await asyncio.sleep(0.01)
    assert (seen[0]["phase"], seen[0]["reason"], seen[0]["source_id"]) == ("waiting", "engine_missing", None)


@pytest.fixture
def at_once(monkeypatch):
    monkeypatch.setattr("core.handlers.model_hub.service.ENGINE_SOON_SECONDS", 0.01)


def test_messages_on_a_new_machine_wait_for_one_engine_however_long_the_net_is_away(tmp_path, at_once):
    """Nobody is asked and nobody is blamed: they say why they wait, and the first engine lets them go on."""

    async def run():
        service, clock, attempts, ask = _new_machine(tmp_path, arrives_after=40)
        gate, slept = asyncio.Event(), []

        async def sleep(seconds):
            slept.append(seconds)
            clock.advance(seconds)
            await gate.wait()

        service.recovery.sleep = sleep
        first, second = [], []
        waiting = [ask(first), ask(second)]
        await _told(first)
        await _told(second)
        gate.set()
        for resolved in await asyncio.gather(*waiting):
            assert resolved.source_id == "src_recovery01"
        assert len(service.adapter.invocations) == 2 and first[-1] is second[-1] is None
        # Twenty minutes, far more than a provider would be waited for, and one attempt at a time for both.
        assert slept == [30.0] * 40 and len({*attempts[:41]}) == 41
        assert service.recovery.annotations(service.store.load()) == {}

    asyncio.run(run())


@pytest.mark.parametrize("taken_back", [True, False])
def test_a_message_says_when_it_waits_for_an_engine_that_is_taken_back(tmp_path, at_once, taken_back):
    """Seen on an installed service: for five minutes the page said only that the Agent was at work."""

    async def run():
        service, _clock, _attempts, ask = _new_machine(tmp_path, arrives_after=0)
        service._engine_was_ready, service.adapter.withdrawn = True, asyncio.Event()
        there, asked = asyncio.Event(), asyncio.Event()

        async def ensure_installed(**_kwargs):
            asked.set()
            await there.wait()

        service.adapter.ensure_installed = ensure_installed
        if taken_back:
            service.adapter.withdrawn.set()
        seen = []
        waiting = ask(seen)
        await asked.wait()
        await asyncio.sleep(0.1)
        said = [(each["phase"], each["reason"], each["source_id"]) for each in seen]
        assert said == ([("waiting", "engine_is_replaced", None)] if taken_back else [])
        there.set()
        assert (await waiting).source_id == "src_recovery01"
        assert not taken_back or seen[1] is None

    asyncio.run(run())


def test_a_message_on_a_new_machine_says_when_the_disk_is_full_and_goes_on_once_there_is_room(tmp_path, at_once):
    """The line is down, then the engine is here and does not fit unpacked, then it is fetched once more and fits."""

    async def run():
        service, clock, attempts, ask = _new_machine(tmp_path, arrives_after=10**6)
        no_net, tries, fetching = service.adapter.ensure_installed, [asyncio.Event() for _ in range(3)], asyncio.Event()

        async def ensure_installed(**kwargs):
            if len(attempts) < 2:
                await no_net(**kwargs)
            attempts.append(clock.now())
            if len(attempts) == 3:
                raise OSError(errno.ENOSPC, "it does not fit unpacked")
            await fetching.wait()
            attempts.extend([clock.now()] * 10**6)

        slept = []

        async def sleep(seconds):
            clock.advance(seconds)
            slept.append(seconds)
            await tries[len(slept) - 1].wait()

        service.adapter.ensure_installed, service.recovery.sleep = ensure_installed, sleep
        seen = []
        waiting = ask(seen)

        async def says(reason):
            async with timeout(5):
                while not seen or seen[-1]["reason"] != reason:
                    await asyncio.sleep(0.01)

        await says("engine_missing")
        tries[0].set()
        tries[1].set()
        await says("engine_has_no_room")
        tries[2].set()
        await says("engine_missing")  # He made room, and it is fetched again.
        fetching.set()
        assert (await waiting).source_id == "src_recovery01"
        assert [each["reason"] for each in seen if each] == ["engine_missing", "engine_has_no_room", "engine_missing"]
        assert seen[-1] is None
        assert len({each["started_at"] for each in seen if each}) == 1

    asyncio.run(run())


@pytest.mark.parametrize("ends", ["he stops it", "the Model Hub is switched off", "Avibe stops"])
def test_a_wait_for_the_first_engine_ends_at_once(tmp_path, at_once, ends):
    async def run():
        service, _clock, attempts, ask = _new_machine(tmp_path, arrives_after=10**6)
        service.recovery.sleep = lambda _seconds: asyncio.Event().wait()
        seen = []
        waiting = ask(seen)
        await _told(seen)
        async with timeout(5):
            if ends == "he stops it":
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
                assert not service._first_engine_task.done()  # The next message finds it going on.
                service._first_engine_task.cancel()
            else:
                if ends == "Avibe stops":
                    service.adapter.stop = AsyncMock()
                    await service.stop()
                else:
                    service.store.load().enabled = False
                    service.recovery.notify()
                with pytest.raises(ModelHubError, match="engine_down"):
                    await waiting
        assert service.adapter.invocations == [] and len(attempts) <= 2 and seen[-1] is None

    asyncio.run(run())


class _GivenUp:
    """An engine that was given up, as the service meets it. It comes up at the try ``comes_up``."""

    def __init__(self, tmp_path, *, cut_off, comes_up):
        self.service, self.clock = clock_service(tmp_path, outcomes=[
            _outcome(RawOutcomeKind.SUCCESS, status=200, source_id="src_recovery01") for _ in range(4)
        ])
        self.cut_off, self.comes_up, self.tries, self.starting = cut_off, comes_up, [], False
        self.due, self.quiet_only, self.withdrawn = self.clock.now().timestamp() + 300, False, False
        self.began = self.clock.now()
        adapter = self.service.adapter
        adapter.next_engine_try, adapter.retry_locked_engine = self.next_engine_try, self.retry_locked_engine
        adapter.ensure_installed, adapter.start = self.ensure_installed, AsyncMock()
        self.service._engine_was_ready = True
        self.service.recovery.sleep = self.sleep

    async def sleep(self, seconds):
        self.clock.advance(seconds)
        await asyncio.sleep(0)

    @property
    def up(self):
        return len(self.tries) >= self.comes_up

    async def next_engine_try(self):
        return None if self.up or self.withdrawn else NextTry(self.due, self.cut_off, self.quiet_only)

    async def retry_locked_engine(self):
        self.starting = True

    async def ensure_installed(self, **_kwargs):
        if self.starting:
            self.starting = False
            self.tries.append(round((self.clock.now() - self.began).total_seconds()))
            self.due = self.clock.now().timestamp() + 600
        if not self.up:
            raise EngineUnavailableError("models.engine.install_failed", reason="engine_quarantined")

    def ask(self, seen, backend="codex"):
        return asyncio.create_task(self.service.resolve_with_recovery(
            backend=backend, model_id="shared-model", request={}, recovery_observer=seen.append,
        ))


@pytest.mark.parametrize("backend", ["claude", "codex"])
def test_work_inside_claude_code_ends_before_it_asks_anew(tmp_path, at_once, backend):
    """It drops a request after nine minutes and makes another, where a limit would begin again. Seen after three of them:
    "API Error: Stream idle timeout - no chunks received", with no word of the engine."""

    async def run():
        engine, seen = _GivenUp(tmp_path, cut_off=True, comes_up=3), []

        async def sleep(seconds):
            await asyncio.sleep(0.02)  # So that the one who waits looks at the clock in between.
            engine.clock.advance(seconds)

        engine.service.recovery.sleep = sleep
        asked = engine.ask(seen, backend)
        if backend == "codex":  # It has no such limit.
            assert (await asyncio.wait_for(asked, 20)).source_id == "src_recovery01"
            return
        with pytest.raises(ModelHubError, match="engine_down"):
            await asyncio.wait_for(asked, 20)
        assert 480 <= (engine.clock.now() - engine.began).total_seconds() < 540
        assert engine.service.adapter.invocations == [] and engine.service._engine_waiters == 0
        assert not seen or seen[-1] is None

    asyncio.run(run())


def _by_its_own_sign_in(service):
    service.store.config.sources = [_source("src_native001", "Own sign-in", channel="native_cli", vendor="anthropic", protocol="anthropic")]
    return _canonicalize_fixed_test_routes(service)["claude"]


def _before_claude_code(service, *, native_ready):
    """A message of Claude Code that has not been handed over yet: its router, the waiting, and the one sign of it."""
    from modules.agents.base import AgentRequest
    from modules.agents.model_hub import wait_for_the_engine

    router = ModelHubRuntimeRouter(service=service, turn_gateway=ModelHubTurnGateway(service), native_cli_ready=native_ready)
    controller, bubble = SimpleNamespace(model_hub_runtime=router, session_turns=SimpleNamespace(in_flight={})), AsyncMock()

    def wait(model):
        request = AgentRequest(
            context=SimpleNamespace(platform_specific={"turn_token": "turn-1"}), message="", user_message="", working_path="",
            base_session_id="", composite_session_id="", session_key="", vibe_agent_model=model,
        )
        return asyncio.create_task(wait_for_the_engine(controller, "claude", request, on_wait=bubble))
    return router, wait, bubble


@pytest.mark.parametrize("goes", ["through the Hub", "by its own sign-in"])
@pytest.mark.parametrize("engine", ["given up", "not here yet"])
def test_a_message_waits_for_the_engine_before_it_is_handed_to_claude_code(tmp_path, at_once, engine, goes):
    """There the clock of the program has not begun, so it may take a night."""

    async def run():
        shown, hub = [], goes == "through the Hub"
        if engine == "given up":
            held = _GivenUp(tmp_path, cut_off=True, comes_up=6)
            service, clock = held.service, held.clock
        else:
            service, clock, _attempts, _ask = _new_machine(tmp_path, arrives_after=80)
        model = _canonicalize_fixed_test_routes(service)["claude"] if hub else _by_its_own_sign_in(service)
        router, wait, bubble = _before_claude_code(service, native_ready=lambda _backend: not hub)

        async def look(seconds):
            await asyncio.sleep(0.02)
            shown.extend(each["reason"] for each in router.own_sign_in_waits.values())
            clock.advance(seconds)

        service.recovery.sleep, began = look, clock.now()
        await asyncio.wait_for(wait(model), 20)
        waited = (clock.now() - began).total_seconds()
        reason = "engine_does_not_start" if engine == "given up" else "engine_missing"
        assert (waited > 1800, set(shown), bubble.await_count) == (hub, {reason} if hub else set(), int(hub))
        assert router.own_sign_in_waits == {} and service.adapter.invocations == []
        await router.turn_gateway.close()

    asyncio.run(run())


def test_a_message_by_its_own_sign_in_does_not_wait_for_who_starts_the_engine(tmp_path, at_once):
    """Just after a start the engine's state is known only to whoever holds its lock."""

    async def run():
        service = _new_machine(tmp_path, arrives_after=10**6)[0]
        model = _by_its_own_sign_in(service)
        router, wait, bubble = _before_claude_code(service, native_ready=lambda _backend: True)
        service.adapter.status = AsyncMock(side_effect=asyncio.Event().wait)
        await asyncio.wait_for(wait(model), 5)
        assert bubble.await_count == 0 and router.own_sign_in_waits == {}
        await router.turn_gateway.close()

    asyncio.run(run())


@pytest.mark.parametrize("engine", ["given up", "not here yet"])
@pytest.mark.parametrize("meanwhile", ["he signs it in", "the settings cannot be read for a moment", "he stops it"])
def test_a_message_that_waits_for_the_engine_asks_its_way_anew(tmp_path, at_once, monkeypatch, engine, meanwhile):
    """He signed Claude Code in with his own subscription meanwhile: this message needs no engine any more."""
    monkeypatch.setattr("modules.agents.model_hub._OWN_SIGN_IN_RECHECK_SECONDS", 0.01)

    async def run():
        service = _GivenUp(tmp_path, cut_off=True, comes_up=10**6).service if engine == "given up" else _new_machine(tmp_path, arrives_after=10**6)[0]

        async def for_ever(_seconds):
            await asyncio.Event().wait()

        service.recovery.sleep = for_ever
        model, signed_in = _canonicalize_fixed_test_routes(service)["claude"], []
        router, wait, _bubble = _before_claude_code(service, native_ready=lambda _backend: bool(signed_in))
        waiting = wait(model)
        async with timeout(5):
            while not router.own_sign_in_waits:
                await asyncio.sleep(0.01)
        if meanwhile == "the settings cannot be read for a moment":
            read, asked = service.store.load, []

            def load():
                asked.append(1)
                if len(asked) < 4:
                    raise OSError("busy")
                return read()

            service.store.load = load
            async with timeout(5):
                while len(asked) < 6:
                    await asyncio.sleep(0.01)
            assert not waiting.done() and router.own_sign_in_waits
        if meanwhile == "he signs it in":
            signed_in.append(1)
            assert _by_its_own_sign_in(service) == model
            await asyncio.wait_for(waiting, 5)
        else:
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        assert router.own_sign_in_waits == {} and service._engine_waiters == 0 and service.adapter.invocations == []
        for task in (service._engine_again_task, service._first_engine_task):
            if task is not None:
                assert not task.done()  # The next message finds it going on.
                task.cancel()
        await router.turn_gateway.close()

    asyncio.run(run())


@pytest.mark.parametrize("cut_off,tries", [(False, [0, 600, 1200]), (True, [300, 900, 1500])])
def test_messages_wait_for_an_engine_that_does_not_start_and_go_by_themselves(tmp_path, at_once, cut_off, tries):
    """A message brings a try forward, but never one that could take Avibe down with it."""

    async def run():
        engine = _GivenUp(tmp_path, cut_off=cut_off, comes_up=3)
        first, second = [], []
        for resolved in await asyncio.wait_for(asyncio.gather(engine.ask(first), engine.ask(second)), 20):
            assert resolved.source_id == "src_recovery01"
        assert engine.tries == tries and len(engine.service.adapter.invocations) == 2
        assert engine.service._engine_waiters == 0 and engine.service.recovery.annotations(engine.service.store.load()) == {}

    asyncio.run(run())


@pytest.mark.parametrize("second", ["comes up", "is given up"])
def test_the_first_failure_of_an_engine_that_worked_is_not_told(tmp_path, at_once, second):
    """Codex asks only once. The message it was asked for must not fail for an engine that is tried again anyway."""

    async def run():
        engine = _GivenUp(tmp_path, cut_off=False, comes_up=1)
        asked, due, tried = [], engine.next_engine_try, engine.ensure_installed

        async def next_engine_try():
            return None if len(asked) < 2 or second == "comes up" else await due()

        async def ensure_installed(**kwargs):
            asked.append(1)
            if second == "comes up" and len(asked) == 2:
                return
            await tried(**kwargs)

        engine.service.adapter.next_engine_try, engine.service.adapter.ensure_installed = next_engine_try, ensure_installed
        assert (await asyncio.wait_for(engine.ask([]), 20)).source_id == "src_recovery01"
        assert len(asked) == (2 if second == "comes up" else 4) and len(engine.service.adapter.invocations) == 1

    asyncio.run(run())


@pytest.mark.parametrize("then", ["it runs", "it is given up", "it never ends"])
def test_a_message_waits_while_another_one_starts_the_engine(tmp_path, at_once, then):
    """Seen with four chats at once: the start of one held the lock, and Claude Code's message failed for it."""

    async def run():
        engine = _GivenUp(tmp_path, cut_off=False, comes_up=0 if then != "it is given up" else 1)
        busy, due, ready = [], engine.next_engine_try, engine.ensure_installed

        async def next_engine_try():
            return None if len(busy) < 3 else await due()

        async def ensure_installed(**kwargs):
            if len(busy) < 3 or then == "it never ends":
                busy.append(engine.clock.now())
                raise EngineUnavailableError("models.engine.install_failed", reason="model_hub_engine_install_already_running")
            await ready(**kwargs)

        engine.service.adapter.next_engine_try, engine.service.adapter.ensure_installed = next_engine_try, ensure_installed
        if then == "it never ends":
            with pytest.raises(ModelHubError, match="engine_down"):
                await asyncio.wait_for(engine.ask([]), 20)
            assert 30 <= (busy[-1] - busy[0]).total_seconds() <= 120  # An engine has thirty seconds to start.
        else:
            assert (await asyncio.wait_for(engine.ask([]), 20)).source_id == "src_recovery01"
            assert len(engine.service.adapter.invocations) == 1

    asyncio.run(run())


def test_the_time_without_an_engine_does_not_count_against_the_wait_for_a_provider(tmp_path, at_once):
    """The provider stumbles, then the engine is given up for twenty minutes. Two minutes are all a provider gets."""

    async def run():
        engine = _GivenUp(tmp_path, cut_off=False, comes_up=0)
        service = engine.service
        service.adapter.outcomes.appendleft(_outcome(RawOutcomeKind.HTTP_ERROR, status=503, code="server_error", source_id="src_recovery01"))
        invoke = service.adapter.invoke

        async def then_the_engine_goes(*args, **kwargs):
            service.adapter.invoke, engine.comes_up = invoke, 3
            return await invoke(*args, **kwargs)

        service.adapter.invoke = then_the_engine_goes
        assert (await asyncio.wait_for(engine.ask([]), 20)).source_id == "src_recovery01"
        assert engine.tries[-1] >= 1200 and len(service.adapter.invocations) == 2

    asyncio.run(run())


@pytest.mark.parametrize("fails", ["as it starts", "once it was asked", "as it answers"])
def test_only_what_never_left_is_asked_again(tmp_path, at_once, fails):
    """What the engine was handed may have run, whatever became of it. Sent again, it would cost twice."""

    async def run():
        engine = _GivenUp(tmp_path, cut_off=False, comes_up=0)
        adapter, calls = engine.service.adapter, []
        invoke = adapter.invoke

        async def once(*args, on_admitted=None):
            calls.append(1)
            if len(calls) > 1:
                return await invoke(*args, on_admitted=on_admitted)
            if fails == "as it starts":  # As the adapter tells it: an outcome, and nothing was admitted.
                return InvokeHandle(_outcome(RawOutcomeKind.NETWORK_ERROR, source_id="src_recovery01", code="engine_down"))
            if fails == "once it was asked":
                on_admitted()
                raise RuntimeError("the connection to the engine broke")
            handle = await invoke(*args, on_admitted=on_admitted)
            handle.outcome = AsyncMock(side_effect=RuntimeError("its answer was lost"))
            return handle

        adapter.invoke = once
        if fails == "as it starts":
            assert (await asyncio.wait_for(engine.ask([]), 20)).source_id == "src_recovery01"
            assert len(calls) == 2
        else:
            with pytest.raises(ModelHubError, match="engine_down"):
                await asyncio.wait_for(engine.ask([]), 20)
            assert len(calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("cut_off", [False, True])
def test_what_a_waiting_message_says_and_what_the_next_one_brings(tmp_path, at_once, cut_off):
    async def run():
        engine, night = _GivenUp(tmp_path, cut_off=cut_off, comes_up=2 if not cut_off else 1), asyncio.Event()

        async def sleep(_seconds):
            await night.wait()

        engine.service.recovery.sleep = sleep
        seen = []
        first = engine.ask(seen)
        async with timeout(5):
            while not seen:
                await asyncio.sleep(0.01)
        due = datetime.fromtimestamp(engine.due, timezone.utc).isoformat()
        assert (seen[0]["reason"], seen[0]["next_eligible_at"], seen[0]["source_id"]) == ("engine_does_not_start", due, None)
        begun = list(engine.tries)
        assert begun == ([] if cut_off else [0])
        soon = engine.ask([])
        await asyncio.sleep(0.05)
        assert engine.tries == begun  # However many come within a minute.
        engine.clock.advance(61)
        late = engine.ask([])
        await asyncio.sleep(0.05)
        assert engine.tries == ([] if cut_off else [0, 61])
        if cut_off:
            engine.comes_up = 0  # He pressed Retry in Settings.
            night.set()
        await asyncio.wait_for(asyncio.gather(first, soon, late), 5)
        assert seen[-1] is None

    asyncio.run(run())


def test_a_message_within_the_minute_after_a_try_brings_the_next_one_when_it_is_over(tmp_path, at_once):
    async def run():
        engine = _GivenUp(tmp_path, cut_off=False, comes_up=2)
        on, sleeping = asyncio.Event(), asyncio.Event()

        async def sleep(seconds):
            sleeping.set()
            await on.wait()
            engine.clock.advance(seconds)

        engine.service.recovery.sleep = sleep
        first = engine.ask([])
        await asyncio.wait_for(sleeping.wait(), 5)
        engine.clock.advance(30)
        second = engine.ask([])
        await asyncio.sleep(0.05)
        on.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)
        assert engine.tries == [0, 60]

    asyncio.run(run())


@pytest.mark.parametrize("ends", ["he stops it", "the Model Hub is switched off", "Avibe stops", "the engine is taken back"])
def test_nobody_waits_and_no_engine_is_tried(tmp_path, at_once, ends):
    async def run():
        engine, night = _GivenUp(tmp_path, cut_off=True, comes_up=9), asyncio.Event()

        async def sleep(seconds):
            await night.wait()
            engine.clock.advance(seconds)

        engine.service.recovery.sleep = sleep
        seen = []
        waiting = engine.ask(seen)
        async with timeout(5):
            while not seen:
                await asyncio.sleep(0.01)
            if ends == "he stops it":
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
            else:
                if ends == "Avibe stops":
                    engine.service.adapter.stop = AsyncMock()
                    await engine.service.stop()
                elif ends == "the engine is taken back":
                    engine.withdrawn = True
                else:
                    engine.service.store.load().enabled = False
                engine.service.recovery.notify()
                with pytest.raises(ModelHubError):
                    await waiting
            night.set()
            while (task := engine.service._engine_again_task) is not None and not task.done():
                await asyncio.sleep(0.01)
        assert engine.tries == [] and seen[-1] is None

    asyncio.run(run())


def test_an_engine_that_always_took_avibe_down_waits_for_a_quiet_moment(tmp_path, at_once):
    async def run():
        engine = _GivenUp(tmp_path, cut_off=True, comes_up=1)
        engine.quiet_only, quiet_at = True, engine.began + timedelta(hours=2)
        engine.service.only_waits_for_the_engine = lambda: engine.clock.now() >= quiet_at
        assert (await asyncio.wait_for(engine.ask([]), 20)).source_id == "src_recovery01"
        assert engine.tries == [7200]

    asyncio.run(run())


@pytest.mark.parametrize("kind,suffix", [
    (RawOutcomeKind.NETWORK_ERROR, "network"), (RawOutcomeKind.TIMEOUT, "timeout"),
])
def test_selected_source_probe_does_not_claim_or_schedule_recovery(tmp_path, kind, suffix):
    async def run():
        service, clock = clock_service(tmp_path, outcomes=[_outcome(kind, source_id="src_recovery01")])
        before = copy.deepcopy(service.store.load().to_payload())
        result = await service.probe_source("src_recovery01", {"model": "shared-model"})
        assert result["reachable"] is False
        assert result["error"] == f"models.source.cooldown.{suffix}"
        assert len(service.adapter.invocations) == 1
        assert service.recovery._sources == {} and clock.delays == []
        assert service.store.load().to_payload() == before
        assert service.events.list() == []
    asyncio.run(run())


def test_routing_blocker_drops_the_blocked_grants_quota_reading(tmp_path):
    """MH-QUOTA-018: A grant routing marks needs_action is re-read, not shown with its pre-block quota."""

    async def run():
        service, _clock = clock_service(tmp_path)
        source = service.store.config.sources[0]
        source.kind, source.billing = "subscription", "monthly"
        reads = []

        async def subscription_quota(source_id, vendor, credential_ref):
            reads.append(source_id)
            return {"plan": None, "windows": []}

        service.adapter.subscription_quota = subscription_quota
        assert (await service.quota_summary())["sources"][0]["state"] == "ok"
        await fail(service, service.store.load().sources[0], "credential_revoked")
        assert service.store.load().sources[0].state_for("shared-model").status == "needs_action"
        await service.quota_summary()
        assert reads == [source.id, source.id]
    asyncio.run(run())
