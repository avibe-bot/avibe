"""When a refusal leaves nothing on the route that can serve without the person, its answer is the last one.

A 503 asks a program to come again. It would then hear of the saved state alone, without the provider's own words.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import aiohttp
import pytest

from config.v2_config import ModelHubSourceStateConfig
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.provenance import (
    TurnOutcomeProjectionInput,
    TurnSupplyBlocker,
    TurnSupplyFacts,
    TurnUpstreamFailure,
    _with_words_already_heard,
    produce_turn_outcome,
    render_turn_outcome_copy,
)
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.test_model_hub_l3 import _canonicalize_fixed_test_routes, _outcome, _service, _source
from tests.test_model_hub_needs_person_launch import _asked
from tests.test_model_hub_runtime import ProtocolObservation, _detail_source, client_module

PROTOCOLS = {"claude": "anthropic", "codex": "openai_responses", "opencode": "openai_chat"}


def _account(source_id="src_refused01", label="Work account", backend="claude", **options):
    return _source(source_id, label, protocol=PROTOCOLS[backend],
                   vendor="anthropic" if backend == "claude" else "openai", **options)


def _answers(status, source, detail="", code=None):
    kind = RawOutcomeKind.SUCCESS if status == 200 else RawOutcomeKind.HTTP_ERROR
    return replace(_outcome(kind, status=status, code=code, source_id=source.id), upstream_detail=detail or None)


def _ask(service, backend="claude"):
    async def ask():
        async with _asked(service, backend) as response:
            body = await response.json(content_type=None)
            return response.status, (body.get("error") or {}).get("message", "")

    return asyncio.run(ask())


@pytest.mark.parametrize("backend, status", [("claude", 424), ("codex", 400), ("opencode", 424)])
def test_the_answer_that_finds_the_refusal_out_is_final_and_keeps_the_providers_words(tmp_path, backend, status):
    """MH-REFUSED-KEY-003."""
    source = _account(backend=backend)
    service = _service(tmp_path, sources=[source], outcomes=[_answers(401, source, "invalid API key")])
    answered, heard = _ask(service, backend)
    assert answered == status
    assert "Work account: credential invalid or lacks permission. Open Models to resolve it." in heard
    assert heard.endswith("Last provider error (Work account, HTTP 401): invalid API key")
    assert service.store.config.sources[0].state_for("shared-model").status == "needs_action"


def test_a_second_account_that_needed_the_person_before_changes_nothing(tmp_path):
    source, earlier = _account(), _account("src_earlier01", "Old account")
    earlier.state = ModelHubSourceStateConfig(
        status="needs_action", detail_key="models.source.needs_action.oauth_expired")
    service = _service(tmp_path, sources=[earlier, source], outcomes=[_answers(401, source, "invalid API key")])
    answered, heard = _ask(service)
    assert answered == 424 and "Old account: " in heard and heard.endswith("invalid API key")


@pytest.mark.parametrize("second", ["cools_first", "cools_last", "own_sign_in", "lacks_the_model"])
def test_a_route_that_may_serve_again_without_the_person_still_asks_to_come_again(tmp_path, second):
    refused, other = _account(), _account("src_second001", "Second account")
    outcomes = [_answers(401, refused, "invalid API key")]
    sources = [refused, other]
    if second == "cools_first":
        sources, outcomes = [other, refused], [_answers(500, other), *outcomes]
    elif second == "cools_last":
        outcomes.append(_answers(500, other))
    elif second == "own_sign_in":
        sources = [refused, _account("src_native001", "Own sign-in", channel="native_cli")]
    else:
        # It refused this one model and stays ready.
        outcomes.append(_answers(404, other, "no such model", code="model_not_found"))
    service = _service(tmp_path, sources=sources, outcomes=outcomes)
    assert _ask(service)[0] == 503


def test_a_state_that_was_not_written_proves_nothing(tmp_path, monkeypatch):
    source = _account()
    service = _service(tmp_path, sources=[source], outcomes=[_answers(401, source, "invalid API key")])
    # As for a key that was replaced while the request ran: this attempt may not speak for the new one.
    monkeypatch.setattr(service, "_settlement_current", lambda *_args: False)
    assert _ask(service)[0] == 503
    assert service.store.config.sources[0].state_for("shared-model").status == "standby"


@pytest.mark.parametrize("cured", [True, False])
def test_the_one_retry_after_a_renewal_comes_before_the_refusal(tmp_path, cured):
    source = _account()
    service = _service(tmp_path, sources=[source], outcomes=[
        _answers(401, source, "token expired"), _answers(200 if cured else 401, source, "" if cured else "token expired")])
    service.adapter.refreshable_credential_refs.add(source.credential_ref)
    answered, heard = _ask(service)
    assert len(service.adapter.requests) == 2
    assert answered == (200 if cured else 424)
    assert cured or heard.endswith("Last provider error (Work account, HTTP 401): token expired")


def test_a_key_inside_the_providers_words_never_reaches_the_person(tmp_path):
    source = _account()
    refused = client_module._reduce_protocol_observation(
        ProtocolObservation(
            outcome="failed_terminal", message="upstream returned HTTP 401", error_envelope_paths=(("error",),),
            error_payload=json.dumps({"type": "error", "error": {
                "type": "authentication_error", "message": "invalid key=sk-live_abcdefghijklmnop"}}).encode(),
        ),
        source=_detail_source(), model_id="shared-model", http_status=401, stream_started=False,
    )
    service = _service(tmp_path, sources=[source], outcomes=[replace(refused, source_id=source.id)])
    answered, heard = _ask(service)
    assert answered == 424 and "sk-live" not in heard
    assert heard.endswith("Last provider error (Work account, HTTP 401): invalid key=[redacted]")


def test_a_turn_keeps_the_providers_words_for_a_later_request_refused_for_the_same_account(tmp_path):
    """Claude Code sends a request of its own first; the person's then hears only the saved state."""
    source = _account()
    service = _service(tmp_path, sources=[source], outcomes=[_answers(401, source, "invalid API key")])
    model = _canonicalize_fixed_test_routes(service)["claude"]

    async def scenario():
        gateway = ModelHubTurnGateway(service)
        try:
            launch = await ModelHubRuntimeRouter(service=service, turn_gateway=gateway).resolve(
                "claude", model, process_scope="fixture", turn_id="turn-one")
            async with aiohttp.ClientSession() as client:
                for _request in ("its own", "the person's"):
                    async with client.post(
                        f"{launch.gateway_base_url}/v1/messages", headers={"Authorization": f"Bearer {launch.gateway_token}"},
                        json={"model": launch.runtime_model, "max_tokens": 1, "messages": [{"role": "user", "content": "Hi"}]},
                    ) as response:
                        assert response.status == 424
            return gateway.correlation.terminal_projection("turn-one", backend="claude")
        finally:
            await gateway.close()

    projection = asyncio.run(scenario())
    assert len(service.adapter.requests) == 1 and projection.outcome == "no_candidate"
    assert render_turn_outcome_copy(projection, "en").endswith(
        "Last provider error (Work account, HTTP 401): invalid API key")


def _facts(reason, source_id="src_refused01"):
    return TurnSupplyFacts("claude", "m", "interrupted", blockers=(TurnSupplyBlocker("Work account", reason, source_id),))


@pytest.mark.parametrize("change", [
    None, "a_third_request", "another_account", "another_reason", "a_malformed_request", "a_missing_model", "no_account", "another_model",
])
def test_the_words_kept_are_only_those_about_this_refusal(change):
    said = TurnUpstreamFailure(source="Work account", http_status=401, detail="its own words",
                               source_id="" if change == "no_account" else "src_refused01")
    refused = _facts("credential_revoked", "" if change == "no_account" else "src_refused01")
    earlier = TurnOutcomeProjectionInput("exhausted", "final_supply_state", refused, last_upstream_failure=said)
    after = TurnOutcomeProjectionInput("no_candidate", "blocked_supply_state", refused)
    if change == "a_third_request":
        earlier = _with_words_already_heard(after, earlier)
    elif change == "another_account":
        after = replace(after, supply_facts=_facts("credential_revoked", "src_second001"))
    elif change == "another_reason":  # Of another model of this account, for one.
        after = replace(after, supply_facts=_facts("balance_exhausted"))
    elif change == "another_model":
        after = replace(after, supply_facts=replace(after.supply_facts, model="other"))
    elif change == "a_malformed_request":
        earlier = replace(produce_turn_outcome("turn.request_nonfallback", upstream_detail="max_tokens is too large"),
                          last_upstream_failure=said)
    elif change == "a_missing_model":
        earlier = produce_turn_outcome("turn.model_unavailable", unavailable_model="other", last_upstream_failure=said)
    kept = _with_words_already_heard(after, earlier)
    if change in {None, "a_third_request"}:
        assert kept == replace(after, last_upstream_failure=said)
    else:
        assert kept is after


def test_a_later_answer_drops_the_words():
    said = TurnUpstreamFailure(source="Work account", http_status=401, detail="its own words", source_id="src_refused01")
    earlier = TurnOutcomeProjectionInput("exhausted", "final_supply_state", _facts("credential_revoked"), last_upstream_failure=said)
    served = produce_turn_outcome("turn.served")
    assert _with_words_already_heard(served, earlier) is served
