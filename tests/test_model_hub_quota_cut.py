"""A Hub Turn's quota cut: the exact evidence its terminal producer classified (Q1)."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from config.v2_config import ModelHubSourceStateConfig
from core.handlers.model_hub.adapter import RawOutcomeKind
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
from core.run_settlement import SETTLED_BY_STOPPED, SETTLED_BY_TERMINAL_RESULT
from tests.test_model_hub_l3 import _outcome, _source
from tests.test_model_hub_retry_lifecycle import configured_service, gateway_client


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


# (outcomes, two hops, expected facts as (source, reset seconds after receipt | None, streamed, output) or None,
#  whether the unchanged outage predicate still sees an unprocessed refusal)
ATTEMPT_CASES = {
    "pre_output_quota": ([_quota(TEAM)], False, (TEAM, None, False, False), True),
    "usage_cap_reset": (
        [_quota(TEAM, error_code="usage_limit_reached", response_received_at=RESET_RECEIVED, quota_reset_advice="3600")],
        False, (TEAM, 3600, False, False), True,
    ),
    "expired_usage_cap_reset": (
        [_quota(TEAM, error_code="usage_limit_reached", response_received_at=_received(2), quota_reset_advice="3600")],
        False, (TEAM, None, False, False), True,
    ),
    "claude_cap_header_reset": (
        [replace(
            _outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error", source_id=TEAM),
            response_received_at=RESET_RECEIVED, claude_rate_limit_headers=_cap_headers(RESET_RECEIVED, 18000),
        )],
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
        False, None, True,
    ),
    # A rate limit is retried once inside the recovery window before the Turn ends.
    "bare_429": ([_outcome(RawOutcomeKind.HTTP_ERROR, status=429, source_id=TEAM)] * 2, False, None, True),
    "generic_rate_limit": (
        [_outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error", source_id=TEAM)] * 2,
        False, None, True,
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
        [_quota(TEAM), _outcome(RawOutcomeKind.HTTP_ERROR, status=503, source_id=BACKUP)], True, None, True,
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


@pytest.mark.parametrize("case,expected_reset", [
    ("live_quota_with_reset", 3600),
    ("live_quota_without_reset", None),
    ("restored_quota_cooldown", None),
    ("restored_rate_limit_cooldown", "none"),
    ("mixed_quota_and_rate_limit", "none"),
])
async def test_a_route_blocked_by_quota_names_its_first_hop_and_only_a_live_trusted_reset(tmp_path, case, expected_reset):
    two_hops = case == "mixed_quota_and_rate_limit"
    sources = [_source(TEAM, "Team"), *([_source(BACKUP, "Backup")] if two_hops else [])]
    if case.startswith("restored") or two_hops:
        retry_at = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        for source, reason in zip(sources, ("rate_limited" if "rate_limit" in case else "quota_exhausted", "rate_limited")):
            source.state = ModelHubSourceStateConfig(
                status="cooldown", retry_at=retry_at, detail_key=f"models.source.cooldown.{reason}",
            )
        outcomes = []
    else:
        advice = {"quota_reset_advice": "3600", "error_code": "usage_limit_reached"} if expected_reset else {}
        outcomes = [_quota(TEAM, response_received_at=RESET_RECEIVED, **advice)]
    service, clock, models = configured_service(tmp_path, sources=sources, outcomes=outcomes)
    clock.offset = time.time() - clock.now().timestamp()
    if outcomes:
        await _post_turn(service, models["codex"])  # An earlier Turn runs the Source out.

    facts, _outage, projection = await _post_turn(service, models["codex"])

    assert (projection.outcome, projection.discriminator) == ("no_candidate", "blocked_supply_state")
    if expected_reset == "none":
        assert facts is None
        return
    assert facts is not None
    assert (facts.source_id, facts.source_label, facts.stream_started, facts.model_output_possible) == (
        TEAM, "Team", False, False,
    )
    assert facts.reset_at == (RESET_RECEIVED + timedelta(seconds=3600) if expected_reset else None)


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


@pytest.mark.parametrize("hours,kept", [(1, True), (-1, False), (None, False)])
def test_a_reset_is_reported_only_while_it_is_still_ahead(tmp_path, hours, kept):
    registry = _registry(tmp_path)
    reset_at = datetime.now(timezone.utc) + timedelta(hours=hours) if hours is not None else None
    registry.record_turn_outcome("turn-live", replace(EXHAUSTED, quota_cut=_evidence(reset_at)))
    assert registry.quota_cut_facts("turn-live", backend="codex").reset_at == (reset_at if kept else None)


@pytest.mark.parametrize("state,later,cut", [
    ("waiting", None, True),
    ("interrupted", None, False),
    ("waiting", "native_attempt", False),
    ("waiting", "gateway_attempt", False),
])
def test_a_refused_native_launch_keeps_its_blocked_quota_evidence_until_a_request_supersedes_it(
    tmp_path, state, later, cut,
):
    registry = TurnCorrelationRegistry(BoundedProvenanceStore(tmp_path / "records.json"))
    registry.mark_no_candidate(
        backend="codex", process_scope="fixture", turn_id="turn-live", requested_model_id="shared-model",
        supply_state=state, quota_cut=_evidence(),
    )
    if later == "native_attempt":
        registry.begin_native_attempt(
            backend="codex", process_scope="fixture", turn_id="turn-live", requested_model_id="shared-model",
            source_id="src_native01", resolved_model_id="shared-model", via_mapping=False,
        )
    elif later == "gateway_attempt":
        registry.begin_attempt("turn-live", source_id="src_primary01", resolved_model_id="shared-model",
                               channel="hub", via_mapping=False)
        registry._traces["turn-live"].pending_attempts.clear()
    facts = registry.quota_cut_facts("turn-live", backend="codex")
    assert (facts is not None) is cut
    if cut:
        assert (facts.stream_started, facts.model_output_possible) == (False, False)
    # Launch evidence never feeds the outage predicate.
    assert registry.unprocessed_route_failure_facts("turn-live", backend="codex") is None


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
