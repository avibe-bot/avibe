"""Exact-attribution turn provenance for process-scoped Model Hub traffic."""

from __future__ import annotations

import asyncio
import atexit
import copy
import json
import logging
import math
import os
import re
import secrets
import threading
import weakref
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic as _monotonic
from typing import Any, Callable, Final, Iterable, Literal, Mapping, Optional

from core.read_attribution import count_logical, track_read_op
from core.agent_core.ai.errors import redact_provider_text
from config.json_time import utc_now_iso as _utc_now_iso
from config.model_hub_archive import SetAsideSource
from config.v2_config import MODEL_HUB_BACKENDS, ModelHubConfig
from modules.agents.catalog import display_name_for_backend
from core.os_errors import format_os_errno

from core.run_settlement import (
    SETTLED_BY_BACKEND_DISABLED,
    SETTLED_BY_BACKEND_REFRESH,
    SETTLED_BY_NO_TERMINAL_RESULT,
    SETTLED_BY_STOPPED,
    SETTLED_BY_TERMINAL_RESULT,
)
from vibe.i18n import t as i18n_t

from .adapter import RawCallOutcome, sanitize_response_correlation_ids
from .classification import (
    MODEL_UNAVAILABLE_CODES,
    UPSTREAM_MACHINE_ERROR_CODES,
    UPSTREAM_POLICY_CODES,
    ResolutionDecision,
    ResolutionReason,
    machine_error_codes,
)
from .events import (
    EVENT_REASON_AUTHORITY,
    RETIRED_PERSISTED_REASON_DEGRADATIONS,
    SOURCE_DETAIL_EVENT_REASONS,
    bounded_diagnostic_detail,
    event_reason_label,
)
from .hosted_turn import TurnHostedTools
from .resolver import (
    BackendName,
    ExactHopInspection,
    ModelHubTurnResolution,
    parse_model_hub_timestamp,
    source_eligible_for_backend,
)
from .state_file import write_state_document


SupplyChannel = Literal["native_cli", "hub"]
# A backend's typed failure kind is a member of that backend's closed vocabulary
# (Vibey: ``NAMED_ERROR_KINDS``), never free text: the record keeps only that shape.
_BACKEND_ERROR_KIND = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
SupplyState = Literal["waiting", "interrupted"]
ScopeKey = tuple[BackendName, str]
logger = logging.getLogger(__name__)

SERVED_HOP_HEADER = "x-avibe-served-hop"
SERVED_HOP_HEADER_MAX_BYTES = 4096
PROVENANCE_SETTLEMENT_WAIT_SECONDS = 2.0
PROVENANCE_WRITE_COALESCE_SECONDS: Final = 15.0


class ServedHopHeaderTooLarge(ValueError):
    """The exact origin cannot be transported in the bounded consumer header."""


class PreparedGatewayRouteConflict(ValueError):
    """A Vibey launch would replace another request's still-owned route."""


@dataclass(frozen=True)
class HopOrigin:
    """Source identity captured at admission, before mutable config can change."""

    provider: str
    api: str
    model: str
    # The serving Source: two Sources can share an origin. Equality stays the
    # origin's; opaque payloads are also bound to the Source's account (C-6 item
    # 6), which the failover strip compares on its own.
    source: str = field(compare=False)
    # The launch Source's credential-free identity (``identity_digest``), taken
    # from the snapshot the origin came from. In memory only: never in
    # ``payload()``, the served-hop header, or persisted provenance.
    identity: str = field(default="", compare=False, repr=False)
    source_kind: str = field(default="unknown", compare=False)

    @staticmethod
    def classify_source(kind: str, vendor: str, base_url: str | None) -> str:
        """Classify the selected Source, never its display name, credential or the gateway URL."""
        if kind == "subscription":
            return "subscription"
        if kind != "api_key":
            return "unknown"
        from vibe.model_hub_runtime.api_key_vendors import is_official_api_key_endpoint, official_api_key_base_url

        try:
            official = official_api_key_base_url(vendor)
            if official and (not base_url or is_official_api_key_endpoint(vendor, base_url)):
                return "official_api_key"
            return "relay_key" if base_url else "unknown"
        except (OSError, ValueError):
            # A missing or unreadable catalog must not turn diagnostics into a routing failure.
            return "unknown"

    def payload(self) -> dict[str, str]:
        return {"provider": self.provider, "api": self.api, "model": self.model}

    def response_headers(self) -> dict[str, str]:
        # JSON escapes keep arbitrary Unicode model ids safe in HTTP headers.
        value = json.dumps(
            {**self.payload(), "source": self.source},
            ensure_ascii=True,
            separators=(",", ":"),
        )
        # ensure_ascii makes character count equal to wire byte count.
        if len(value) > SERVED_HOP_HEADER_MAX_BYTES:
            raise ServedHopHeaderTooLarge("Served-hop header exceeds its transport bound")
        headers = {SERVED_HOP_HEADER: value, "x-avibe-source-kind": self.source_kind}
        if self.api == "openai_responses" and self.source_kind == "official_api_key":
            from vibe.model_hub_runtime.api_key_vendors import responses_reasoning_shape

            shape = responses_reasoning_shape(self.provider, None)
            if shape:
                headers["x-avibe-responses-reasoning"] = shape
        return headers


# The user ended the turn: a Stop, or turning its backend off. Its outcome is
# canceled, never a provider stream failure.
_USER_CANCELLATIONS = frozenset({SETTLED_BY_STOPPED, SETTLED_BY_BACKEND_DISABLED})


@dataclass(frozen=True)
class AttemptIdentity:
    source_id: str
    resolved_model_id: str
    channel: SupplyChannel
    stripped_reasoning_efforts: tuple[str, ...] = ()
    declared_reasoning_efforts: tuple[str, ...] = ()
    origin: HopOrigin | None = None

    def payload(self) -> dict:
        payload = {
            "source_id": self.source_id,
            "configured_model_id": self.resolved_model_id,
            "channel": self.channel,
        }
        if self.stripped_reasoning_efforts:
            payload["stripped_reasoning_efforts"] = list(
                self.stripped_reasoning_efforts
            )
            payload["declared_reasoning_efforts"] = list(
                self.declared_reasoning_efforts
            )
        if self.origin is not None:
            payload["origin"] = self.origin.payload()
        return payload


@dataclass(frozen=True)
class ExactHopBlocker:
    source_id: str
    model_id: str
    reason: str

    def payload(self) -> dict:
        return {
            "source_id": self.source_id,
            "model_id": self.model_id,
            "reason": self.reason,
        }


def exact_hop_blockers(
    resolution: ModelHubTurnResolution,
) -> tuple[ExactHopBlocker, ...]:
    """Project every blocked persisted hop from the canonical live inspection."""

    blockers = []
    for inspection in resolution.inspected_hops:
        if (
            inspection.runnable
            or inspection.source_id is None
            or inspection.model_id is None
        ):
            continue
        reason = inspection.reason
        if (
            inspection.source is not None
            and EVENT_REASON_AUTHORITY.get(str(reason)) != "structural"
        ):
            if inspection.backoff or inspection.recovery == "in_flight":
                reason = "network" if inspection.backoff else "cooldown"
            elif inspection.cooldown:
                reason = "cooldown"
            elif inspection.reason in SOURCE_DETAIL_EVENT_REASONS:
                reason = SOURCE_DETAIL_EVENT_REASONS[inspection.reason]
            elif inspection.source.state.detail_key is not None:
                reason = SOURCE_DETAIL_EVENT_REASONS.get(
                    inspection.source.state.detail_key,
                    reason,
                )
        if reason is None:
            continue
        blockers.append(
            ExactHopBlocker(
                source_id=inspection.source_id,
                model_id=inspection.model_id,
                reason=reason,
            )
        )
    return tuple(blockers)


@dataclass(frozen=True)
class TurnSupplyBlocker:
    source: str
    reason: str
    # The Source's id, so a surface can open the Source the copy names.
    source_id: str = ""


@dataclass(frozen=True)
class TurnSupplyFacts:
    backend: BackendName
    model: str
    supply_state: SupplyState
    source: str = ""
    retry_at: str = ""
    blockers: tuple[TurnSupplyBlocker, ...] = ()


@dataclass(frozen=True)
class TurnUpstreamFailure:
    """The last upstream refusal or connection failure behind a failed turn."""

    source: str
    # None when the transport did not expose an upstream HTTP status. A
    # protocol-level failure can still have answered through an HTTP 2xx
    # envelope, so this is not by itself a connection verdict.
    http_status: int | None
    # Redacted and bounded by the engine client; display only. Empty when the
    # provider supplied a status but no readable diagnostic message.
    detail: str
    connection_error: bool = False
    # The Source's id, so a surface can open the Source the copy names.
    source_id: str = ""
    # The exact model id this hop sent the Source (a mapped target, not the
    # menu id), and whether that Source's list held it when the hop was admitted.
    model_id: str = ""
    inventory_member: bool = True


@dataclass(frozen=True)
class TurnOutcomeRenderingRule:
    outcome: str
    discriminator: str
    copy_keys: tuple[tuple[str, str | None], ...]
    # Appended to the summary when the turn carries its last upstream failure:
    # an upstream refusal, or a connection that no upstream answered.
    upstream_failure_key: str | None = None
    upstream_failure_without_status_key: str | None = None
    connection_failure_key: str | None = None
    # Replaces the summary when the failing hop's model is absent from its
    # Source's list, whatever the Route origin; diagnostics remain in the
    # existing provenance details rather than becoming a suffix.
    passthrough_model_key: str | None = None
    # Only a Models change clears this refusal: the same input fails the same way until
    # then, so it waits for an explicit retry instead of the automatic startup retries.
    holds_input: bool = False


# This is the only executable projection of the authoritative section 4.5 matrix.
TURN_OUTCOME_RENDERING_AUTHORITY: dict[str, TurnOutcomeRenderingRule] = {
    "turn.served": TurnOutcomeRenderingRule(
        outcome="served",
        discriminator="any",
        copy_keys=(("default", None),),
    ),
    "turn.exhausted": TurnOutcomeRenderingRule(
        outcome="exhausted",
        discriminator="final_supply_state",
        copy_keys=(
            ("waiting", "modelHub.launch.waiting"),
            ("waiting_without_retry", "modelHub.launch.waiting_without_retry"),
            ("interrupted", "modelHub.launch.interrupted"),
        ),
        upstream_failure_key="modelHub.launch.last_upstream_failure",
        upstream_failure_without_status_key="modelHub.launch.last_upstream_failure_without_status",
        connection_failure_key="modelHub.launch.last_connection_failure",
        passthrough_model_key="modelHub.launch.passthrough_model_unlisted",
    ),
    "turn.model_unavailable": TurnOutcomeRenderingRule(
        outcome="exhausted", discriminator="model_unavailable",
        copy_keys=(
            ("attributed", "modelHub.launch.model_unavailable"),
            ("default", "modelHub.launch.model_unavailable_no_source"),
        ),
    ),
    "turn.refused": TurnOutcomeRenderingRule(
        outcome="exhausted", discriminator="request_refused",
        copy_keys=(("default", "modelHub.launch.request_refused"),),
    ),
    "turn.streamed_refusal": TurnOutcomeRenderingRule(
        outcome="failed_terminal", discriminator="request_refused",
        copy_keys=(("default", "modelHub.launch.request_refused"),),
    ),
    "turn.request_nonfallback": TurnOutcomeRenderingRule(
        outcome="failed_terminal",
        discriminator="request_nonfallback",
        copy_keys=(
            ("default", "modelHub.launch.request_incompatible"),
            ("upstream_detail", "modelHub.launch.request_incompatible_detail"),
        ),
        passthrough_model_key="modelHub.launch.passthrough_model_unlisted",
    ),
    "turn.engine_down": TurnOutcomeRenderingRule(
        outcome="failed_terminal",
        discriminator="engine_down",
        copy_keys=(
            ("default", "modelHub.errors.engine_down"),
            ("stream_started", "modelHub.errors.engine_down_streamed"),
        ),
    ),
    "turn.engine_locked": TurnOutcomeRenderingRule(
        outcome="failed_terminal", discriminator="engine_locked",
        copy_keys=(("default", "modelHub.launch.engine_locked"),),
    ),
    "turn.streamed_fallback": TurnOutcomeRenderingRule(
        outcome="failed_terminal",
        discriminator="streamed_fallback",
        copy_keys=(
            ("next_current", "modelHub.launch.retry"),
            ("waiting", "modelHub.launch.waiting"),
            ("interrupted", "modelHub.launch.interrupted"),
            ("transition_unpersisted", "modelHub.errors.stream_interrupted"),
        ),
        upstream_failure_key="modelHub.launch.last_upstream_failure",
        upstream_failure_without_status_key="modelHub.launch.last_upstream_failure_without_status",
        connection_failure_key="modelHub.launch.last_connection_failure",
        passthrough_model_key="modelHub.launch.passthrough_model_unlisted",
    ),
    "turn.no_candidate.unconfigured": TurnOutcomeRenderingRule(
        outcome="no_candidate",
        discriminator="route_unconfigured",
        copy_keys=(("interrupted", "modelHub.launch.route_unconfigured"),),
        holds_input=True,
    ),
    "turn.no_candidate.set_aside": TurnOutcomeRenderingRule(
        outcome="no_candidate",
        discriminator="route_set_aside",
        copy_keys=(
            ("interrupted", "modelHub.launch.route_set_aside"),
            ("interrupted_many", "modelHub.launch.route_set_aside_many"),
        ),
        holds_input=True,
    ),
    "turn.no_candidate.unlisted": TurnOutcomeRenderingRule(
        outcome="no_candidate",
        discriminator="model_unlisted",
        copy_keys=(("interrupted", "modelHub.launch.model_unlisted"),),
        holds_input=True,
    ),
    "turn.no_candidate.blocked": TurnOutcomeRenderingRule(
        outcome="no_candidate",
        discriminator="blocked_supply_state",
        copy_keys=(
            ("waiting", "modelHub.launch.waiting"),
            ("waiting_without_retry", "modelHub.launch.waiting_without_retry"),
            ("unreadable", "modelHub.launch.credential_unreadable"),
            ("interrupted", "modelHub.launch.interrupted"),
        ),
        upstream_failure_key="modelHub.launch.last_upstream_failure",
        upstream_failure_without_status_key="modelHub.launch.last_upstream_failure_without_status",
        connection_failure_key="modelHub.launch.last_connection_failure",
        passthrough_model_key="modelHub.launch.passthrough_model_unlisted",
    ),
    "turn.canceled": TurnOutcomeRenderingRule(
        outcome="canceled",
        discriminator="fsm_canceled",
        copy_keys=(("default", None),),
    ),
}


@dataclass(frozen=True)
class QuotaNotice:
    source: str
    reset_at: datetime | None = None


@dataclass(frozen=True)
class QuotaCutEvidence:
    """The cut a terminal producer classified, naming one exact hop: its quota is used up, or it is ``away``.

    Produced only from that hop's own classification, or
    from the live state of every hop that blocked the route. Notice copy,
    a bare 429 or a generic rate limit never produces one. ``reset_at`` is that
    hop's validated provider reset in UTC, never prose, generic retry advice
    or a restored cooldown deadline.
    """

    requested_model: str
    source_id: str
    source_label: str
    reset_at: datetime | None = None
    stream_started: bool = False
    away: bool = False
    # It names its reset in words only, and its Source rests no longer than after a rate limit. So the tries keep their distances.
    paced: bool = False
    # It refused this request again after it had answered others: the request is the reason, not the provider.
    alone: bool = False


@dataclass(frozen=True)
class QuotaCutFacts:
    """A Hub Turn ended because a Source's quota ran out or it was ``away``, as its terminal producer classified it.

    ``cause`` is the same for both: an older Avibe then goes on with the work too, and only names the wrong reason.
    """

    cause: Literal["quota_exhausted"]
    backend: BackendName
    requested_model: str
    source_id: str
    source_label: str
    # Still in the future when read; otherwise omitted.
    reset_at: datetime | None
    stream_started: bool
    model_output_possible: bool
    away: bool = False
    paced: bool = False
    alone: bool = False


@dataclass(frozen=True)
class TurnOutcomeProjectionInput:
    outcome: str
    discriminator: str
    supply_facts: TurnSupplyFacts | None = None
    stream_started: bool = False
    next_current_changed: bool = False
    source_transition_persisted: bool | None = None
    # Redacted, bounded upstream error text for this turn's reply only.
    upstream_detail: str | None = None
    # An OS-generated reason, separate from summary copy and upstream text.
    local_error_detail: str | None = None
    # The last fallback-class upstream refusal, appended to supply copy.
    last_upstream_failure: TurnUpstreamFailure | None = None
    # Display-only inventory context; never a verdict about why upstream failed.
    passthrough_model: str | None = None
    refused_sources: tuple[str, ...] = ()
    unavailable_model: str | None = None
    quota_notice: QuotaNotice | None = None
    # Classification evidence, never copy: ``quota_notice`` is display only.
    quota_cut: QuotaCutEvidence | None = None


def turn_outcome_failing_source_id(projection: TurnOutcomeProjectionInput) -> str | None:
    """The Source a failed turn's copy names first, by id: the last upstream
    refusal, else the first Source that blocked the route. ``None`` when the
    failure names no Source."""

    failure = projection.last_upstream_failure
    if failure is not None and failure.source_id:
        return failure.source_id
    facts = projection.supply_facts
    for blocker in facts.blockers if facts is not None else ():
        if blocker.source_id:
            return blocker.source_id
    return None


class TurnOutcomeProductionError(ValueError):
    """A terminal outcome is missing a fact required by the copy matrix."""


def _turn_outcome_rule(
    projection: TurnOutcomeProjectionInput,
) -> TurnOutcomeRenderingRule:
    matches = tuple(
        rule
        for rule in TURN_OUTCOME_RENDERING_AUTHORITY.values()
        if rule.outcome == projection.outcome
        and rule.discriminator == projection.discriminator
    )
    if len(matches) != 1:
        raise TurnOutcomeProductionError(
            "Turn outcome does not match its rendering discriminator"
        )
    return matches[0]


_PROVIDER_DETAIL_NONCONTENT_RE = re.compile(r"[\s\"'`()\[\]{},:]+")


def _has_readable_detail_text(detail: str) -> bool:
    tokens = [tok for tok in _PROVIDER_DETAIL_NONCONTENT_RE.split(detail) if tok]
    return any(
        tok.lower() != "null" and any(ch.isalnum() for ch in tok)
        for tok in tokens
    )


def has_readable_provider_detail(detail: str | None) -> bool:
    """Whether provider error text holds something a person can read.

    Empty JSON containers (``{}``, ``[]``), JSON objects/lists whose values
    carry no readable text or number (e.g. ``{"error":{}}``, ``{"error":null}``,
    ``{"error":{"message":""}}``), bare ``null``, quotes, brackets,
    punctuation, or whitespace alone carry no explanation; a short word,
    sentence, or code does. Unparseable/truncated JSON falls back to the plain
    text check.
    """
    if not isinstance(detail, str):
        return False
    stripped = detail.strip()
    if not stripped:
        return False
    if stripped[0] in "{[":
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            stack: list[object] = [parsed]
            while stack:
                current = stack.pop()
                if isinstance(current, dict):
                    stack.extend(current.values())
                elif isinstance(current, list):
                    stack.extend(current)
                elif current is None or isinstance(current, bool):
                    continue
                elif isinstance(current, int):
                    return True
                elif isinstance(current, float):
                    if math.isfinite(current):
                        return True
                elif isinstance(current, str) and _has_readable_detail_text(current):
                    return True
            return False
    return _has_readable_detail_text(stripped)


def _turn_outcome_variant(
    projection: TurnOutcomeProjectionInput,
    rule: TurnOutcomeRenderingRule,
) -> str:
    copy_keys = dict(rule.copy_keys)
    if (
        projection.source_transition_persisted is False
        and "transition_unpersisted" in copy_keys
    ):
        return "transition_unpersisted"
    if "attributed" in copy_keys and projection.last_upstream_failure and projection.last_upstream_failure.source:
        return "attributed"
    if projection.next_current_changed and "next_current" in copy_keys:
        return "next_current"
    if projection.stream_started and "stream_started" in copy_keys:
        return "stream_started"
    if has_readable_provider_detail(projection.upstream_detail) and "upstream_detail" in copy_keys:
        return "upstream_detail"
    if (
        projection.supply_facts is not None
        and projection.supply_facts.supply_state == "waiting"
        and not projection.supply_facts.retry_at
        and "waiting_without_retry" in copy_keys
    ):
        return "waiting_without_retry"
    blockers = projection.supply_facts.blockers if projection.supply_facts is not None else ()
    if "interrupted_many" in copy_keys and len(blockers) > 1:
        return "interrupted_many"
    if "unreadable" in copy_keys and {blocker.reason for blocker in blockers} == {"credential_unreadable"}:
        return "unreadable"
    if (
        projection.supply_facts is not None
        and projection.supply_facts.supply_state in copy_keys
    ):
        return projection.supply_facts.supply_state
    return "default"


def produce_turn_outcome(
    decision: str,
    *,
    config: ModelHubConfig | None = None,
    resolution: ModelHubTurnResolution | None = None,
    attempted_hop: tuple[str, str] | None = None,
    stream_started: bool = False,
    source_transition_persisted: bool | None = None,
    upstream_detail: str | None = None,
    refused_sources: tuple[str, ...] = (),
    unavailable_model: str | None = None,
    last_upstream_failure: TurnUpstreamFailure | None = None,
) -> TurnOutcomeProjectionInput:
    """Produce complete terminal facts from one authoritative matrix row."""

    rule = TURN_OUTCOME_RENDERING_AUTHORITY.get(decision)
    if rule is None:
        raise TurnOutcomeProductionError("Unknown turn-outcome matrix decision")
    variants = {variant for variant, _key in rule.copy_keys}
    if decision == "turn.model_unavailable" and not unavailable_model:
        raise TurnOutcomeProductionError("Model refusal requires the attempted model")
    if decision == "turn.streamed_fallback" and source_transition_persisted is None:
        raise TurnOutcomeProductionError(
            "Streamed fallback is missing its Source-transition persistence fact"
        )
    requires_exact_supply = bool(
        variants & {"next_current", "waiting", "interrupted"}
    ) and source_transition_persisted is not False
    if requires_exact_supply and (config is None or resolution is None):
        raise TurnOutcomeProductionError(
            "Turn outcome production is missing its exact-chain inspection"
        )

    next_current_changed = False
    supply_facts = None
    if requires_exact_supply:
        assert config is not None and resolution is not None
        if "next_current" in variants:
            if attempted_hop is None:
                raise TurnOutcomeProductionError(
                    "Turn outcome production is missing its attempted hop"
                )
            next_hop = (
                resolution.candidate_hops[0]
                if resolution.candidate_hops
                else None
            )
            if next_hop is not None:
                next_identity = (next_hop.source_id, next_hop.model_id)
                if next_identity == attempted_hop:
                    raise TurnOutcomeProductionError(
                        "Settled streamed fallback left the attempted hop current"
                    )
                next_current_changed = True
        if not next_current_changed:
            recovered_after_exhaustion = (
                decision in {"turn.exhausted", "turn.no_candidate.blocked"}
                and resolution.supply_status in {"ok", "degraded"}
                and bool(resolution.candidate_hops)
            )
            if recovered_after_exhaustion:
                supply_facts = TurnSupplyFacts(
                    backend=resolution.backend,
                    model=resolution.requested_model or resolution.target_model,
                    supply_state="waiting",
                )
            elif resolution.supply_status not in {"waiting", "interrupted"}:
                raise TurnOutcomeProductionError(
                    "Turn outcome production requires a terminal supply state"
                )
            else:
                supply_facts = turn_supply_facts(config, resolution)

    projection = TurnOutcomeProjectionInput(
        outcome=rule.outcome,
        discriminator=rule.discriminator,
        supply_facts=supply_facts,
        stream_started=stream_started,
        next_current_changed=next_current_changed,
        source_transition_persisted=source_transition_persisted,
        upstream_detail=(
            upstream_detail
            if "upstream_detail" in variants and has_readable_provider_detail(upstream_detail)
            else None
        ),
        refused_sources=refused_sources,
        unavailable_model=unavailable_model,
        last_upstream_failure=(
            last_upstream_failure if rule.upstream_failure_key is not None or refused_sources or unavailable_model else None
        ),
        # Names the hop that failed last, so a mapped target or a later fallback
        # hop is attributed exactly; a connection failure is no upstream answer.
        passthrough_model=(
            last_upstream_failure.model_id
            if rule.passthrough_model_key is not None
            and last_upstream_failure is not None
            and last_upstream_failure.model_id
            and not last_upstream_failure.inventory_member
            and not last_upstream_failure.connection_error
            else None
        ),
    )
    if _turn_outcome_variant(projection, rule) not in dict(rule.copy_keys):
        raise TurnOutcomeProductionError(
            "Turn outcome production is missing its required rendering fact"
        )
    return projection


def no_candidate_decision(
    config: ModelHubConfig,
    resolution: ModelHubTurnResolution,
) -> str:
    """Choose the matrix row for a turn that has no runnable hop.

    An id the backend's model list does not hold has an empty effective Route
    unless a manual Route row was retained for it, so an empty chain for such
    an id is the list's answer rather than a Route the user can configure.
    """

    if getattr(resolution, "route_reason", None) == "set_aside":
        return "turn.no_candidate.set_aside"
    if not resolution.route_unconfigured:
        return "turn.no_candidate.blocked"
    requested = resolution.requested_model
    if requested and all(
        model.id != requested for model in config.agents[resolution.backend].models
    ):
        return "turn.no_candidate.unlisted"
    return "turn.no_candidate.unconfigured"


def is_unlisted_model_outcome(projection: TurnOutcomeProjectionInput | None) -> bool:
    """Whether a turn was refused because its backend's list does not hold its model."""

    rule = TURN_OUTCOME_RENDERING_AUTHORITY["turn.no_candidate.unlisted"]
    return projection is not None and (projection.outcome, projection.discriminator) == (
        rule.outcome,
        rule.discriminator,
    )


def outcome_holds_input(projection: TurnOutcomeProjectionInput | None) -> bool:
    """Whether a refused turn's input waits for an explicit retry, as its matrix row says."""

    return projection is not None and any(
        rule.holds_input
        and (rule.outcome, rule.discriminator) == (projection.outcome, projection.discriminator)
        for rule in TURN_OUTCOME_RENDERING_AUTHORITY.values()
    )


def quota_cut_or_none(compute: Callable[[], Any], *, context: str) -> Any:
    """Run one piece of quota-cut evidence work; a failure means no facts.

    Evidence is computed while a failure is produced or settled. It must never
    change how that failure ends, so an error is logged (type and context only)
    and treated as "no quota cut".
    """

    try:
        return compute()
    except Exception as exc:
        logger.warning("Model Hub quota-cut evidence skipped (%s): %s", context, type(exc).__name__)
        return None


# The endings a quota cut can be: every fallback walk exhausted, a route whose
# hops were all blocked, or a stream that failed after output began.
_QUOTA_CUT_ENDINGS: Final = frozenset(
    (rule.outcome, rule.discriminator)
    for decision, rule in TURN_OUTCOME_RENDERING_AUTHORITY.items()
    if decision in {"turn.exhausted", "turn.no_candidate.blocked", "turn.streamed_fallback"}
)


def is_quota_cut_ending(projection: TurnOutcomeProjectionInput) -> bool:
    """An ending a cut may explain; an interrupted route owes the user an action instead.

    The rest after an outage is short, so it may just be over when the request gives up.
    """

    facts, cut = projection.supply_facts, projection.quota_cut
    return (projection.outcome, projection.discriminator) in _QUOTA_CUT_ENDINGS and (
        facts is None or facts.supply_state == "waiting"
        or (cut is not None and cut.away and facts.supply_state != "interrupted")
    )


REQUEST_NONFALLBACK_TURN_OUTCOME = produce_turn_outcome(
    "turn.request_nonfallback"
)
ENGINE_DOWN_TURN_OUTCOME = produce_turn_outcome("turn.engine_down")
ENGINE_LOCKED_TURN_OUTCOME = produce_turn_outcome("turn.engine_locked")


@dataclass(frozen=True)
class TurnOutcomeCopy:
    key: str
    params: Mapping[str, Any]


def supply_interruption_reason(
    config: ModelHubConfig,
    resolution: ModelHubTurnResolution,
) -> str:
    """Return the exact-chain structural reason used by events and copy facts."""

    structural_reason = resolution.structural_blocker_reason
    if structural_reason in {
        "route_unconfigured",
        "set_aside",
        "source_missing",
        "model_unsupported",
        "native_cli_unavailable",
    }:
        return structural_reason
    order = config.effective_source_order(resolution.backend)
    sources_by_id = {source.id: source for source in config.sources}
    enabled_sources = [
        sources_by_id[source_id]
        for source_id in order
        if source_id in sources_by_id
    ]
    if not enabled_sources:
        if config.sources and not any(
            source_eligible_for_backend(source, resolution.backend)
            for source in config.sources
        ):
            return "no_eligible_source"
        return "no_enabled_source"
    if not any(
        source_eligible_for_backend(source, resolution.backend)
        for source in enabled_sources
    ):
        return "no_eligible_source"
    return "model_unsupported"


def supply_blocker_reason(inspection: ExactHopInspection) -> str | None:
    """The event reason a blocked hop shows: live recovery first, then saved Source state."""

    source = inspection.source
    reason = inspection.reason
    if reason not in EVENT_REASON_AUTHORITY and source is not None:
        reason = (
            inspection.cooldown_reason
            if inspection.cooldown_reason in EVENT_REASON_AUTHORITY
            else SOURCE_DETAIL_EVENT_REASONS.get(inspection.reason or source.state.detail_key or "", reason)
        )
    return reason if reason in EVENT_REASON_AUTHORITY else None


def _set_aside_route_sources(
    config: ModelHubConfig,
    resolution: ModelHubTurnResolution,
) -> tuple[SetAsideSource, ...]:
    """The set-aside Sources that left this route without live hops, in route order."""

    by_id = {source.id: source for source in config.set_aside_sources if source.id}
    manual_override = getattr(resolution, "manual_override", None)
    if manual_override is not None and manual_override.set_aside_ids:
        ids = tuple(dict.fromkeys(manual_override.set_aside_ids))
    elif config.set_aside_orders.get(resolution.backend):
        ids = tuple(dict.fromkeys(config.set_aside_orders[resolution.backend]))
    else:
        return tuple(config.set_aside_sources)
    return tuple(by_id.get(source_id, SetAsideSource(id=source_id, display_name=None)) for source_id in ids)


def turn_supply_facts(
    config: ModelHubConfig,
    resolution: ModelHubTurnResolution,
) -> TurnSupplyFacts:
    """Project user-visible facts from one canonical exact-chain inspection."""

    model = resolution.requested_model or resolution.target_model
    supply_state: SupplyState = (
        "waiting" if resolution.supply_status == "waiting" else "interrupted"
    )
    cooling = tuple(
        hop
        for hop in resolution.inspected_hops
        if hop.temporary_blocker and not hop.runnable
    )
    blockers: list[TurnSupplyBlocker] = []
    if getattr(resolution, "route_reason", None) == "set_aside":
        for entry in _set_aside_route_sources(config, resolution):
            # No live detail page exists for a set-aside Source, so source_id stays empty.
            blockers.append(
                TurnSupplyBlocker(
                    source=(entry.display_name or "").strip(),
                    reason="set_aside",
                )
            )
    for inspection in resolution.inspected_hops:
        if inspection.runnable:
            continue
        source = inspection.source
        reason = supply_blocker_reason(inspection)
        if reason is None:
            continue
        blockers.append(
            TurnSupplyBlocker(
                source=(
                    source.display_name
                    if source is not None
                    else str(inspection.source_id or "")
                ),
                reason=reason,
                source_id=str(inspection.source_id or ""),
            )
        )
    if supply_state == "interrupted" and not blockers:
        blockers.append(
            TurnSupplyBlocker(
                source="",
                reason=supply_interruption_reason(config, resolution),
            )
        )
    return TurnSupplyFacts(
        backend=resolution.backend,
        model=model,
        supply_state=supply_state,
        source=", ".join(hop.source.display_name for hop in cooling if hop.source is not None),
        retry_at=min(
            (hop.retry_at for hop in cooling if hop.retry_at),
            key=parse_model_hub_timestamp,
            default="",
        ),
        blockers=tuple(blockers),
    )


def project_turn_outcome_copy(
    projection: TurnOutcomeProjectionInput,
) -> TurnOutcomeCopy | None:
    """Project copy from the recorded outcome and its sole matrix discriminator."""

    rule = _turn_outcome_rule(projection)
    quota = projection.quota_notice
    if quota is not None:
        if quota.reset_at is None:
            return TurnOutcomeCopy("modelHub.recovery.quota", {"source": quota.source})
        return TurnOutcomeCopy("modelHub.recovery.quota_reset", {"source": quota.source, "reset_at": quota.reset_at})
    copy_keys = dict(rule.copy_keys)
    variant = _turn_outcome_variant(projection, rule)
    if variant not in copy_keys:
        raise TurnOutcomeProductionError(
            "Turn outcome bypassed production without its required rendering fact"
        )
    key = copy_keys[variant]
    if key is None:
        return None
    if projection.unavailable_model:
        params = {"model": projection.unavailable_model}
        if variant == "attributed":
            assert projection.last_upstream_failure is not None
            params["source"] = projection.last_upstream_failure.source
        return TurnOutcomeCopy(key, params)
    facts = projection.supply_facts
    return TurnOutcomeCopy(
        key=key,
        params={
            "model": facts.model if facts is not None else "",
            "backend": facts.backend if facts is not None else "",
            "source": facts.source if facts is not None else "",
            "retry_at": facts.retry_at if facts is not None else "",
            "blockers": facts.blockers if facts is not None else (),
            "detail": projection.upstream_detail or "",
        },
    )


def quota_reset_duration(seconds: float, language: str) -> str | None:
    """Relative duration for ``seconds``, always rounded up; None when not positive."""
    if seconds <= 0:
        return None
    if seconds < 300:
        return i18n_t("modelHub.recovery.quota_duration_few_minutes", language)
    if seconds < 3600:
        minutes = math.ceil(seconds / 300) * 5
        if minutes < 60:
            return i18n_t("modelHub.recovery.quota_duration_minutes", language, count=minutes)
        return i18n_t("modelHub.recovery.quota_duration_hour", language)
    hours = math.ceil(seconds / 3600)
    if hours < 24:
        if hours == 1:
            return i18n_t("modelHub.recovery.quota_duration_hour", language)
        return i18n_t("modelHub.recovery.quota_duration_hours", language, count=hours)
    days = math.ceil(seconds / 86400)
    if days == 1:
        return i18n_t("modelHub.recovery.quota_duration_day", language)
    return i18n_t("modelHub.recovery.quota_duration_days", language, count=days)


def render_turn_outcome_copy(
    projection: TurnOutcomeProjectionInput,
    language: str,
    *,
    include_reset_time: bool = True,
) -> str | None:
    copy = project_turn_outcome_copy(projection)
    if copy is None:
        return None
    if projection.quota_notice is not None:
        # The notice replaces the entire ending, including any upstream diagnostic.
        quota = projection.quota_notice
        if not include_reset_time or quota.reset_at is None or quota.reset_at.tzinfo is None:
            return i18n_t("modelHub.recovery.quota", language, source=quota.source)
        duration = quota_reset_duration((quota.reset_at - datetime.now(timezone.utc)).total_seconds(), language)
        if duration is None:
            return i18n_t("modelHub.recovery.quota", language, source=quota.source)
        return i18n_t("modelHub.recovery.quota_reset", language, source=quota.source, duration=duration)
    rule = _turn_outcome_rule(projection)
    if projection.passthrough_model and rule.passthrough_model_key is not None:
        # The actionable summary stays short. Attempt statuses, source names and
        # safe upstream text remain in provenance for the existing failure details.
        return i18n_t(rule.passthrough_model_key, language, model=projection.passthrough_model)
    params = dict(copy.params)
    if projection.refused_sources:
        params["source"] = i18n_t("modelHub.hostedTools.listSeparator", language).join(projection.refused_sources)
    blockers = params.get("blockers", ())
    if isinstance(blockers, tuple):
        blocker_separator = i18n_t("modelHub.blockerSeparator", language)
        rendered = []
        for blocker in blockers:
            if not isinstance(blocker, TurnSupplyBlocker):
                continue
            label = event_reason_label(blocker.reason, language)
            rendered.append(
                f"{blocker.source}{blocker_separator}{label}" if blocker.source else label
            )
        params["blockers"] = i18n_t("modelHub.blockerJoiner", language).join(rendered)
        if copy.key == "modelHub.launch.credential_unreadable":
            params["source"] = i18n_t("modelHub.blockerJoiner", language).join(dict.fromkeys(blocker.source for blocker in blockers))
            params["detail"] = i18n_t("modelHub.errors.credential_storage_unreadable", language)
        elif copy.key in {"modelHub.launch.route_set_aside", "modelHub.launch.route_set_aside_many"}:
            unnamed = i18n_t("modelHub.unnamedProvider", language)
            names = [blocker.source or unnamed for blocker in blockers if isinstance(blocker, TurnSupplyBlocker)] or [unnamed]
            params["source"] = i18n_t("modelHub.hostedTools.listSeparator", language).join(names)
    if params.get("backend"):
        params["backend"] = display_name_for_backend(params["backend"])
    text = i18n_t(copy.key, language, **params)
    failure = projection.last_upstream_failure
    suffix_key = (
        rule.connection_failure_key
        if failure is not None and failure.connection_error
        else (
            rule.upstream_failure_key
            if failure is not None and failure.http_status is not None
            else rule.upstream_failure_without_status_key
        )
    )
    if failure is not None and has_readable_provider_detail(failure.detail) and suffix_key is not None:
        text = " ".join((
            text,
            i18n_t(
                suffix_key, language,
                source=failure.source, status=failure.http_status, detail=failure.detail,
            ),
        ))
    return text


# The request id for a turn's own single attempt: the native CLI path, where
# the turn and the request really are one thing.
TURN_REQUEST = "turn"


def turn_clock() -> float:
    """The one clock on which a Turn's opening and a Source's refusal are compared."""

    return _monotonic()


@dataclass
class TurnTrace:
    turn_id: str
    agent: BackendName
    requested_model_id: str
    scope_key: ScopeKey
    failed_attempts: list[dict] = field(default_factory=list)
    served: Optional[dict] = None
    # Later gateway requests can replace `served`; a Turn that already got
    # model output must not acquire permission to replay its initiating input.
    model_output_possible: bool = False
    terminal_error: Optional[dict] = None
    # One entry per in-flight request, keyed by request id, in arrival order.
    # An attempt identity describes a request, not a turn, and one launched
    # process issues concurrent requests on one turn's credentials — so a
    # single slot has each arrival overwrite the identity of whichever request
    # is actually awaiting an upstream result, and the loser settles with no
    # record of what served it.
    pending_attempts: dict[str, AttemptIdentity] = field(default_factory=dict)
    # Attempts can settle before their HTTP request exits, or be absent while
    # recovery waits. Route replacement must wait for the whole request.
    gateway_requests: set[str] = field(default_factory=set)
    model_supply_state: Optional[SupplyState] = None
    blockers: list[dict] = field(default_factory=list)
    gateway_source_id: Optional[str] = None
    gateway_request_model_id: Optional[str] = None
    gateway_model_id: Optional[str] = None
    ambiguous: bool = False
    terminal_outcome: TurnOutcomeProjectionInput | None = None
    # The quota cut of the Turn's current ending, or None. Set only when that
    # ending's projection qualifies; every later ending (a new attempt, a
    # backend failure, an engine or launch refusal) replaces it.
    ending_quota_cut: QuotaCutEvidence | None = None
    admission_closed: bool = False
    # Set once the owning turn enters terminal delivery or runner cleanup so
    # provenance readers can await the imminent ``settle()`` instead of racing
    # off-loop terminal persistence (#5548).
    finishing: bool = False
    # Monotonic deadline stamped once when ``finishing`` transitions False -> True
    # so a stuck unsettled trace never stalls subsequent provenance lookups.
    finishing_deadline: float | None = None
    # Both causes veto mutation. Backend acknowledgments keep terminal copy
    # readable; explicit user cancellation suppresses live copy as before.
    outcome_frozen: Literal["backend_failure", "user_cancellation"] | None = None
    recovery_requests: dict[str, dict] = field(default_factory=dict)
    # The request whose surfaced attempt set ``terminal_error``, and that exact
    # value: a handed-back request withdraws only its own terminal.
    terminal_error_by: Optional[tuple[str, dict]] = None
    # Vibey: the hosted tools the turn's first resolution froze, with each
    # search tool's executor order. Written once; settings apply next turn.
    hosted_tools: Optional[TurnHostedTools] = None
    # The processing tier the turn's latest resolution asked for (``"fast"`` or
    # None, fast_mode.py). A turn that resolves once keeps it; a Vibey turn
    # follows its Session, so its next request runs at the tier named last.
    speed: Optional[str] = None
    # Vibey: per Source, the identity digest the turn's native content is bound
    # to, claimed by its first admitted pinned request. Each entry is written once.
    pinned_identities: dict[str, str] = field(default_factory=dict)
    # Launch time. A Source refused since then has already answered this Turn.
    opened_at: float = field(default_factory=lambda: turn_clock())

    @property
    def pending_attempt(self) -> Optional[AttemptIdentity]:
        """The in-flight attempt this turn has been waiting on longest.

        Turn-terminal readers — cancellation, interruption, settlement — need
        one identity for a turn that may hold several. The oldest is the only
        stable choice: entries are removed as their requests settle, so
        whatever is still first arrived before all the others and cannot be
        displaced by a later one.
        """

        for identity in self.pending_attempts.values():
            return identity
        return None


@dataclass
class ProcessScope:
    token: str
    active_turns: set[str] = field(default_factory=set)
    ambiguous_turns: set[str] = field(default_factory=set)
    prepared_routes: dict[str, "PreparedGatewayRoute"] = field(default_factory=dict)
    routing_conflicts: set[str] = field(default_factory=set)
    untracked_use: bool = False
    request_scoped: bool = False
    # The credential each route launched from this scope authenticates with,
    # one per distinct route rather than one per launch. `token` identifies
    # the process; these identify a route within it, which is what routing
    # actually needs: an upstream model id is not unique across routes, so a
    # credential that names only the process cannot answer which route a
    # request for that model belongs to.
    route_tokens: dict["PreparedGatewayRoute", str] = field(default_factory=dict)


@dataclass(frozen=True)
class PreparedGatewayRoute:
    requested_model_id: str
    resolved_model_id: str
    source_id: str
    gateway_request_model_id: str
    primary_origin: HopOrigin | None = None
    # Vibey only: the primary Source's identity at launch. ``HopOrigin`` compares
    # without it, but a route under another identity is another route, so its
    # credential carries the launch identity the gateway compares against.
    primary_identity: str = ""
    # The request's pre-translation selection, not the provider's wire spelling.
    routing_effort: str | None = None


@dataclass(frozen=True)
class GatewayCredential:
    """What a gateway credential answers for: a process, and maybe a route."""

    scope_key: ScopeKey
    route: Optional[PreparedGatewayRoute] = None


@dataclass(frozen=True)
class GatewayRouting:
    """Where a gateway request goes, and which turn — if any — owns it."""

    caller_model_id: Optional[str]
    owner_turn_id: Optional[str]


class GatewayTurnTerminalizer:
    """One funnel for every exit after an exact gateway identity is prepared."""

    def __init__(
        self,
        registry: "TurnCorrelationRegistry",
        *,
        backend: str,
        token: str,
        request_metadata: Mapping[str, str] | None = None,
    ) -> None:
        self._registry = registry
        self._backend = backend
        self._token = token
        self._request_metadata = (
            dict(request_metadata) if isinstance(request_metadata, Mapping) else None
        )
        # One gateway request, one identity. Every attempt this terminalizer
        # records is filed under it, so concurrent requests on one turn cannot
        # overwrite each other's provenance.
        self._request_id = secrets.token_hex(8)
        self.turn_id = registry._open_prepared_gateway_turn(
            backend=backend,
            token=token,
            request_id=self._request_id,
            request_metadata=self._request_metadata,
        )
        self._prepared_turn_id = self.turn_id
        route = registry.prepared_gateway_route(
            backend=backend, token=token, request_metadata=self._request_metadata,
        )
        self.primary_origin = route.primary_origin if route else None
        self.routing_effort = route.routing_effort if route else None
        self._stream_started = False
        self._attempt_started = False
        self._downstream_canceled = False
        self._recovery_closed = False
        # This request's exit, staged so it commits as one registry write.
        self._staged_exit: dict | None = None
        self._exit_committed = False
        self.on_attribution_released: Callable[[], None] | None = None

    def __enter__(self) -> "GatewayTurnTerminalizer":
        return self

    def __exit__(self, exc_type, _exc, _traceback) -> None:
        try:
            if self._downstream_canceled or exc_type is asyncio.CancelledError:
                return
            self.commit_exit()
            if self._exit_committed:
                # A classified exit is this request's whole ending; the
                # unclassified fallback below is only for requests without one.
                return
            self._registry._terminalize_gateway_exit(
                self.turn_id,
                request_id=self._request_id,
                stream_started=self._stream_started,
            )
        finally:
            self._registry.close_gateway_request(self._prepared_turn_id, request_id=self._request_id)

    def resolution_model(self, gateway_model_id: str) -> Optional[str]:
        """Return the uniquely prepared caller model for this gateway request."""

        routing = self._registry.claim_gateway_request(
            backend=self._backend,
            token=self._token,
            prepared_turn_id=self.turn_id,
            request_id=self._request_id,
            gateway_model_id=gateway_model_id,
            request_metadata=self._request_metadata,
        )
        self.turn_id = routing.owner_turn_id
        if self.turn_id is None:
            self._registry.close_gateway_request(self._prepared_turn_id, request_id=self._request_id)
        if self.turn_id is None and self.on_attribution_released is not None:
            release, self.on_attribution_released = self.on_attribution_released, None
            release()
        return routing.caller_model_id

    def fail(
        self,
        reason: Literal["invalid_parameter", "protocol_error"],
    ) -> None:
        self._staged_exit = {**(self._staged_exit or {}), "fail_reason": reason}

    def pinned_hop(self, source_id: str, model_id: str | None) -> tuple[str, str | None]:
        """The exact hop an ``x-avibe-pin-source`` request was rendered for, from explicit or immutable data.

        A continuation names its model (``x-avibe-pin-model``: the served-hop
        model of the response it continues). Otherwise the pin is the launch's
        primary hop, whose origin this route credential fixes. A pin that is
        neither has no model and matches no hop. Nothing turn-wide is read: a
        turn may have concurrent requests.
        """

        if model_id is None and self.primary_origin is not None and self.primary_origin.source == source_id:
            model_id = self.primary_origin.model
        return source_id, model_id

    def hand_back(self) -> None:
        """End this request without an exit of its own: its caller re-sends the content.

        A pinned Vibey request the gateway cannot serve (``pin_unavailable``)
        is re-rendered and sent again in the same turn. Attempts it made stay
        recorded; the turn settles on the request that follows.
        """

        self._registry.withdraw_terminal_error(self.turn_id, request_id=self._request_id)
        self._registry.clear_prepared_attempt(self.turn_id, request_id=self._request_id)
        self._staged_exit = None
        self._exit_committed = True

    def engine_down(self, *, local_error_detail: str | None = None) -> None:
        self._registry._terminalize_gateway_exit(
            self.turn_id,
            request_id=self._request_id,
            reason="engine_down",
            local_error_detail=local_error_detail,
            stream_started=self._stream_started,
            force=True,
        )

    def mark_no_candidate(
        self,
        supply_state: SupplyState,
        blockers: Iterable[ExactHopBlocker] = (),
    ) -> None:
        self._staged_exit = {
            **(self._staged_exit or {}), "no_candidate": (supply_state, tuple(blockers)),
        }

    def begin_attempt(
        self,
        *,
        source_id: str,
        resolved_model_id: str,
        channel: SupplyChannel,
        via_mapping: bool,
        stripped_reasoning_efforts: tuple[str, ...] = (),
        declared_reasoning_efforts: tuple[str, ...] = (),
        origin: HopOrigin | None = None,
    ) -> None:
        self._attempt_started = True
        self._registry.begin_attempt(
            self.turn_id,
            source_id=source_id,
            resolved_model_id=resolved_model_id,
            channel=channel,
            via_mapping=via_mapping,
            stripped_reasoning_efforts=stripped_reasoning_efforts,
            declared_reasoning_efforts=declared_reasoning_efforts,
            origin=origin,
            request_id=self._request_id,
        )

    def finish_attempt(
        self,
        *,
        outcome: RawCallOutcome,
        decision: ResolutionDecision,
    ) -> None:
        self._attempt_started = True
        self._registry.finish_attempt(
            self.turn_id,
            outcome=outcome,
            decision=decision,
            request_id=self._request_id,
        )

    def mark_stream_started(self) -> None:
        self._stream_started = True

    def record_quota_cut(self, evidence: QuotaCutEvidence) -> None:
        """Attach a quota cut to the attempt this request just surfaced."""

        self._registry.record_attempt_quota_cut(self.turn_id, request_id=self._request_id, evidence=evidence)

    def update_recovery(self, snapshot: dict | None) -> None:
        if self._recovery_closed:
            return
        if snapshot is None:
            self._recovery_closed = True
        self._registry.update_recovery(
            self.turn_id, backend=self._backend, request_id=self._request_id, snapshot=snapshot,
        )

    def record_turn_outcome(
        self,
        turn_outcome: TurnOutcomeProjectionInput | None,
    ) -> None:
        """Keep the settlement projection attached to the correlated turn event."""

        self.commit_exit(turn_outcome, has_outcome=True)

    def commit_exit(
        self,
        turn_outcome: TurnOutcomeProjectionInput | None = None,
        *,
        has_outcome: bool = False,
    ) -> None:
        """Commit this request's staged exit and projection as one write."""

        staged, self._staged_exit = self._staged_exit, None
        if staged is None and not has_outcome:
            return
        self._exit_committed = True
        self._registry.commit_gateway_exit(
            self.turn_id,
            request_id=self._request_id,
            stream_started=self._stream_started,
            turn_outcome=turn_outcome,
            has_outcome=has_outcome,
            **(staged or {}),
        )

    def mark_downstream_canceled(self) -> None:
        """Clear a prepared-only attempt before the outer stopped settlement."""

        if not self._attempt_started:
            self._registry.clear_prepared_attempt(
                self.turn_id,
                request_id=self._request_id,
            )
        self._downstream_canceled = True


def _terminal_reason(decision: ResolutionDecision) -> str:
    code = decision.error_code or ""
    if code == "stream_interrupted":
        return "stream_interrupted"
    if code in {"request_incompatible", "upstream_request_invalid"}:
        return "invalid_parameter"
    if code == "tool_incompatible":
        return "tool_incompatible"
    return "protocol_error"


def _response_correlation_payload(values: object) -> dict[str, list[dict[str, str]]]:
    """Serialize only the adapter's bounded, allowlisted response IDs."""

    ids = sanitize_response_correlation_ids(values)
    if not ids:
        return {}
    return {
        "response_correlation_ids": [
            {"header": header, "value": value}
            for header, value in ids
        ]
    }


def _degrade_persisted_provenance(record: dict) -> dict:
    degraded = dict(record)
    attempts = degraded.get("failed_attempts")
    if not isinstance(attempts, list):
        return degraded
    degraded_attempts = []
    for attempt in attempts:
        if not isinstance(attempt, dict):
            degraded_attempts.append(attempt)
            continue
        degraded_attempt = dict(attempt)
        reason = degraded_attempt.get("reason")
        if isinstance(reason, str):
            degraded_attempt["reason"] = RETIRED_PERSISTED_REASON_DEGRADATIONS.get(
                reason,
                reason,
            )
        degraded_attempts.append(degraded_attempt)
    degraded["failed_attempts"] = degraded_attempts
    return degraded


def _atexit_flush_provenance_store(
    store_ref: weakref.ReferenceType[BoundedProvenanceStore],
) -> None:
    store = store_ref()
    if store is None:
        return
    try:
        store.close()
    except Exception:
        pass


class BoundedProvenanceStore:
    """Atomic, bounded persistence for exact turn records.

    Maintains an in-memory read cache invalidated by file stat signature when
    clean, and optionally coalesces disk writes over ``coalesce_seconds`` while
    serving dirty records immediately from memory.
    """

    def __init__(
        self,
        path: Path,
        *,
        max_entries: int = 500,
        coalesce_seconds: float = 0.0,
    ):
        self.path = path
        self.max_entries = max_entries
        self.coalesce_seconds = max(0.0, float(coalesce_seconds))
        self._lock = threading.RLock()
        self._flush_lock = threading.Lock()
        self._cache_records: list[dict] | None = None
        self._cache_by_turn_id: dict[str, dict] = {}
        self._cache_stat_sig: tuple[int, int, int, int] | None = None
        self._dirty: bool = False
        self._mutation_seq: int = 0
        self._flush_timer: threading.Timer | None = None
        self._timer_gen: int = 0
        self._closed: bool = False
        self._atexit_handler: Callable[[], None] | None = None
        self._atexit_finalizer: weakref.finalize | None = None
        if self.coalesce_seconds > 0.0:
            store_ref = weakref.ref(self)

            def _on_exit() -> None:
                _atexit_flush_provenance_store(store_ref)

            self._atexit_handler = _on_exit
            atexit.register(_on_exit)
            finalizer = weakref.finalize(self, atexit.unregister, _on_exit)
            finalizer.atexit = False
            self._atexit_finalizer = finalizer

    def _uses_custom_io(self) -> bool:
        return (
            self.path is None
            or "_read" in self.__dict__
            or "_write" in self.__dict__
            or "_read_path" in self.__dict__
            or "_write_path" in self.__dict__
            or type(self)._read is not BoundedProvenanceStore._read
            or type(self)._write is not BoundedProvenanceStore._write
            or type(self)._read_path is not BoundedProvenanceStore._read_path
            or type(self)._write_path is not BoundedProvenanceStore._write_path
        )

    @staticmethod
    def _stat_sig(path: Path) -> tuple[int, int, int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)

    @staticmethod
    def _read_path_with_stat(
        path: Path,
    ) -> tuple[list[dict], tuple[int, int, int, int] | None]:
        try:
            with track_read_op("hub_state_io"), path.open("r", encoding="utf-8") as handle:
                st = os.fstat(handle.fileno())
                sig = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
                raw = handle.read()
                count_logical("hub_state_io", read_bytes=st.st_size)
        except OSError:
            return [], None
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return [], sig
        if not isinstance(payload, list):
            return [], sig
        return [
            _degrade_persisted_provenance(item)
            for item in payload
            if isinstance(item, dict)
        ], sig

    @staticmethod
    def _read_path(path: Path) -> list[dict]:
        records, _ = BoundedProvenanceStore._read_path_with_stat(path)
        return records

    def _read(self) -> list[dict]:
        return self._read_path(self.path)

    def _write_path(self, path: Path, records: list[dict]) -> None:
        trimmed = records[-self.max_entries :] if self.max_entries > 0 else []
        write_state_document(path, trimmed)

    def _write(self, records: list[dict]) -> None:
        self._write_path(self.path, records)

    def _set_cache_locked(
        self,
        records: list[dict],
        stat_sig: tuple[int, int, int, int] | None,
    ) -> None:
        by_turn_id: dict[str, dict] = {}
        for item in records:
            tid = str(item.get("turn_id") or "")
            if tid:
                by_turn_id[tid] = item
        self._cache_records = records
        self._cache_by_turn_id = by_turn_id
        self._cache_stat_sig = stat_sig

    def _ensure_cache_fresh_locked(self) -> list[dict]:
        if self._dirty and self._cache_records is not None:
            return self._cache_records
        current_sig = self._stat_sig(self.path)
        if self._cache_records is not None and current_sig == self._cache_stat_sig:
            return self._cache_records
        records, loaded_sig = self._read_path_with_stat(self.path)
        self._set_cache_locked(records, loaded_sig)
        assert self._cache_records is not None
        return self._cache_records

    def _compute_records_with_put(
        self,
        current: list[dict],
        turn_id: str,
        stored: dict,
    ) -> list[dict]:
        records = [
            item
            for item in current
            if str(item.get("turn_id") or "") != turn_id
        ]
        records.append(stored)
        if self.max_entries <= 0:
            return []
        if len(records) > self.max_entries:
            return records[-self.max_entries :]
        return records

    def _apply_put_locked(self, turn_id: str, stored: dict) -> None:
        records = self._ensure_cache_fresh_locked()
        if turn_id in self._cache_by_turn_id:
            records = [
                item
                for item in records
                if str(item.get("turn_id") or "") != turn_id
            ]
        records.append(stored)
        if self.max_entries <= 0:
            records = []
            self._cache_by_turn_id.clear()
        else:
            if len(records) > self.max_entries:
                evicted = records[: len(records) - self.max_entries]
                records = records[-self.max_entries :]
                for old in evicted:
                    old_tid = str(old.get("turn_id") or "")
                    if old_tid and self._cache_by_turn_id.get(old_tid) is old:
                        self._cache_by_turn_id.pop(old_tid, None)
            self._cache_by_turn_id[turn_id] = stored
        self._cache_records = records

    def _arm_timer_locked(self) -> None:
        if self._closed or self.coalesce_seconds <= 0.0 or self._flush_timer is not None:
            return
        self._timer_gen += 1
        gen = self._timer_gen
        timer = threading.Timer(self.coalesce_seconds, self._scheduled_flush, args=(gen,))
        timer.daemon = True
        self._flush_timer = timer
        timer.start()

    def _scheduled_flush(self, timer_gen: int) -> None:
        with self._lock:
            if self._timer_gen != timer_gen:
                return
            self._flush_timer = None
            if not self._dirty:
                return
        try:
            self.flush()
        except Exception as exc:
            logger.warning(
                "Scheduled flush of Model Hub turn provenance failed (%s): %s",
                self.path,
                exc,
            )

    def _unregister_atexit(self) -> None:
        finalizer = self._atexit_finalizer
        self._atexit_finalizer = None
        if finalizer is not None:
            finalizer.detach()
        handler = self._atexit_handler
        self._atexit_handler = None
        if handler is not None:
            try:
                atexit.unregister(handler)
            except Exception:
                pass

    def put(self, record: dict) -> None:
        turn_id = str(record.get("turn_id") or "")
        if not turn_id:
            raise ValueError("turn_id is required")
        if self._uses_custom_io():
            with self._lock:
                records = [
                    item
                    for item in self._read()
                    if str(item.get("turn_id") or "") != turn_id
                ]
                records.append(record)
                self._write(records)
            return

        stored = _degrade_persisted_provenance(copy.deepcopy(record))
        with self._lock:
            if self.coalesce_seconds > 0.0 and not self._closed:
                self._apply_put_locked(turn_id, stored)
                self._mutation_seq += 1
                self._dirty = True
                self._arm_timer_locked()
                return

        # Immediate durable mode (coalesce_seconds == 0.0) or post-close write.
        # Lock order is strictly _flush_lock -> _lock.
        with self._flush_lock:
            with self._lock:
                if self.coalesce_seconds > 0.0 and not self._closed:
                    self._apply_put_locked(turn_id, stored)
                    self._mutation_seq += 1
                    self._dirty = True
                    self._arm_timer_locked()
                    return
                current = self._ensure_cache_fresh_locked()
                next_records = self._compute_records_with_put(current, turn_id, stored)
                self._write(next_records)
                self._set_cache_locked(next_records, self._stat_sig(self.path))
                self._mutation_seq += 1
                self._dirty = False

    def flush(self) -> bool:
        """Persist buffered provenance records if dirty.

        Returns ``True`` when a disk write ran, ``False`` when already clean.
        Lock ordering is strictly ``_flush_lock -> _lock``.
        """
        with self._flush_lock:
            timer_to_cancel: threading.Timer | None = None
            with self._lock:
                if not self._dirty or self._cache_records is None:
                    return False
                timer_to_cancel = self._flush_timer
                self._flush_timer = None
                if timer_to_cancel is not None:
                    self._timer_gen += 1
                snapshot = list(self._cache_records)
                seq = self._mutation_seq
            if timer_to_cancel is not None:
                timer_to_cancel.cancel()

            try:
                self._write(snapshot)
            except BaseException:
                with self._lock:
                    if self._dirty and self.coalesce_seconds > 0.0 and not self._closed:
                        self._arm_timer_locked()
                raise

            written_sig = self._stat_sig(self.path)
            with self._lock:
                if self._mutation_seq == seq:
                    self._cache_stat_sig = written_sig
                    self._dirty = False
                else:
                    self._dirty = True
                    if self.coalesce_seconds > 0.0 and not self._closed:
                        self._arm_timer_locked()
            return True

    def drain(self) -> bool:
        """Cancel any pending flush timer and persist all dirty records."""
        flushed = False
        while True:
            with self._lock:
                timer = self._flush_timer
                self._flush_timer = None
                if timer is not None:
                    self._timer_gen += 1
                dirty = self._dirty
            if timer is not None:
                timer.cancel()
            if not dirty:
                return flushed
            if self.flush():
                flushed = True
            else:
                return flushed

    def close(self) -> None:
        """Stop coalescing timers and synchronously flush any buffered records."""
        with self._lock:
            self._closed = True
            timer = self._flush_timer
            self._flush_timer = None
            if timer is not None:
                self._timer_gen += 1
        if timer is not None:
            timer.cancel()
        self._unregister_atexit()
        try:
            self.drain()
        except OSError as exc:
            logger.warning(
                "Model Hub turn provenance flush failed at close (%s): %s",
                self.path,
                exc,
            )

    def get(self, turn_id: str) -> Optional[dict]:
        if self._uses_custom_io():
            with self._lock:
                return next(
                    (
                        dict(item)
                        for item in reversed(self._read())
                        if item.get("turn_id") == turn_id
                    ),
                    None,
                )
        with self._lock:
            self._ensure_cache_fresh_locked()
            key = str(turn_id or "")
            item = self._cache_by_turn_id.get(key) if key else None
            if item is not None and item.get("turn_id") == turn_id:
                return copy.deepcopy(item)
            return None

    def latest_for_model(self, backend: str, model_id: str) -> Optional[dict]:
        if self._uses_custom_io():
            with self._lock:
                return next(
                    (
                        dict(record)
                        for record in reversed(self._read())
                        if record.get("agent") == backend
                        and record.get("requested_model_id") == model_id
                    ),
                    None,
                )
        with self._lock:
            records = self._ensure_cache_fresh_locked()
            for record in reversed(records):
                if (
                    record.get("agent") == backend
                    and record.get("requested_model_id") == model_id
                ):
                    return copy.deepcopy(record)
            return None


def _with_words_already_heard(
    outcome: TurnOutcomeProjectionInput | None, earlier: TurnOutcomeProjectionInput | None,
) -> TurnOutcomeProjectionInput | None:
    """Keep what a provider said to an earlier request of this Turn when a later one is refused for the same reason.

    Claude Code asks with a request of its own before it sends the person's: that one hears the provider, and the
    person's only the saved state. The same Source must block the same model for the same reason: what it said about
    another model or a malformed request does not explain this refusal.
    """

    said = earlier.last_upstream_failure if earlier is not None else None
    if (
        earlier is None or said is None or not said.source_id or outcome is None or outcome.outcome != "no_candidate"
        or outcome.last_upstream_failure is not None or earlier.outcome not in {"exhausted", "no_candidate"}
    ):
        return outcome
    before, now = (
        {(facts.model, blocker.reason) for blocker in facts.blockers if blocker.source_id == said.source_id} if facts else set()
        for facts in (earlier.supply_facts, outcome.supply_facts)
    )
    return replace(outcome, last_upstream_failure=said) if before & now else outcome


class TurnCorrelationRegistry:
    """Correlate process credentials to the existing Workbench turn token."""

    def __init__(
        self, store: BoundedProvenanceStore,
        *, on_recovery_changed: Callable[[str], None] | None = None,
    ):
        self.store = store
        self._lock = threading.RLock()
        self._scopes: dict[ScopeKey, ProcessScope] = {}
        self._credentials: dict[str, GatewayCredential] = {}
        self._turn_scopes: dict[str, set[ScopeKey]] = {}
        self._traces: dict[str, TurnTrace] = {}
        self._settlement_waiters: dict[
            str, list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]]
        ] = {}
        self.on_recovery_changed = on_recovery_changed

    def _readable_trace(
        self, turn_id: str, backend: str | None = None, *,
        allow_closed: bool = False, allow_acknowledged: bool = False,
    ) -> TurnTrace | None:
        """Called under the registry lock; attribution is never inferred."""

        trace = self._traces.get(turn_id)
        if (
            trace is None or trace.ambiguous
            or (trace.outcome_frozen and not (allow_acknowledged and trace.outcome_frozen == "backend_failure"))
            or (trace.admission_closed and not allow_closed)
            or (backend is not None and trace.agent != backend)
        ):
            return None
        keys = self._turn_scopes.get(turn_id, set())
        if not keys or any(
            key[0] != trace.agent or (scope := self._scopes.get(key)) is None
            or scope.untracked_use or turn_id in scope.ambiguous_turns
            or turn_id not in scope.active_turns
            for key in keys
        ):
            return None
        return trace

    def terminal_projection(self, turn_id: str, *, backend: str) -> TurnOutcomeProjectionInput | None:
        with self._lock:
            trace = self._readable_trace(turn_id, backend, allow_closed=True, allow_acknowledged=True)
            if (
                trace is None or (trace.pending_attempts and not trace.outcome_frozen) or trace.terminal_outcome is None
                or trace.terminal_outcome.outcome in {"served", "canceled"}
            ):
                return None
            return trace.terminal_outcome

    def unprocessed_route_failure_facts(self, turn_id: str, *, backend: str) -> TurnSupplyFacts | None:
        """Positive, exact Turn evidence for retaining work after a temporary refusal."""
        with self._lock:
            trace = self._readable_trace(turn_id, backend, allow_closed=True, allow_acknowledged=True)
            projection = self.terminal_projection(turn_id, backend=backend)
            if (
                trace is not None and not trace.model_output_possible
                and projection is not None and not projection.stream_started
                and projection.outcome in {"exhausted", "no_candidate"}
                and projection.supply_facts is not None
                and projection.supply_facts.supply_state == "waiting"
                and projection.supply_facts.blockers
            ):
                return projection.supply_facts
            return None

    def unprocessed_route_failure(self, turn_id: str, *, backend: str) -> bool:
        return self.unprocessed_route_failure_facts(turn_id, backend=backend) is not None

    def quota_cut_facts(self, turn_id: str, *, backend: str) -> QuotaCutFacts | None:
        """Positive, exact evidence that this Turn ended because a Source's quota ran out, or it was away.

        Separate from ``unprocessed_route_failure_facts``: a cut after possible
        output or tools is still a quota cut, but never permission to replay the
        input. Readable from terminal production until ``settle()`` disposes of
        the trace, after the Turn's terminal result has been emitted.
        """

        with self._lock:
            trace = self._readable_trace(turn_id, backend, allow_closed=True, allow_acknowledged=True)
            if trace is None or (trace.pending_attempts and not trace.outcome_frozen):
                return None
            evidence = trace.ending_quota_cut
            if evidence is None:
                return None
            reset_at = evidence.reset_at
            if reset_at is not None and reset_at <= datetime.now(timezone.utc):
                reset_at = None
            return QuotaCutFacts(
                cause="quota_exhausted",
                backend=trace.agent,
                requested_model=evidence.requested_model,
                source_id=evidence.source_id,
                source_label=evidence.source_label,
                reset_at=reset_at,
                stream_started=evidence.stream_started,
                model_output_possible=trace.model_output_possible or evidence.stream_started,
                away=evidence.away,
                paced=evidence.paced,
                alone=evidence.alone,
            )

    def recovery_snapshot(self, turn_id: str) -> list[dict]:
        with self._lock:
            trace = self._readable_trace(turn_id)
            return [dict(item) for item in trace.recovery_requests.values()] if trace else []

    def update_recovery(
        self, turn_id: str | None, *, backend: str, request_id: str, snapshot: dict | None,
    ) -> None:
        if turn_id is None:
            return
        changed = False
        with self._lock:
            trace = self._readable_trace(turn_id, backend)
            if trace is None:
                return
            previous = trace.recovery_requests.get(request_id)
            current = {**snapshot, "request_id": request_id} if snapshot is not None else None
            if previous != current:
                changed = True
                if current is None:
                    trace.recovery_requests.pop(request_id, None)
                else:
                    trace.recovery_requests[request_id] = current
        if changed and self.on_recovery_changed is not None:
            self._notify_recovery_changed(turn_id)

    def _notify_recovery_changed(self, turn_id: str) -> None:
        if self.on_recovery_changed is not None:
            try:
                self.on_recovery_changed(turn_id)
            except Exception:
                logger.exception("Could not publish Model Hub recovery activity")

    @staticmethod
    def _scope_key(backend: str, process_scope: str) -> ScopeKey:
        if backend not in MODEL_HUB_BACKENDS:
            raise ValueError("unsupported backend")
        normalized = str(process_scope or "").strip()
        if not normalized:
            raise ValueError("process scope is required")
        return backend, normalized  # type: ignore[return-value]

    @staticmethod
    def _request_identity(
        request_metadata: Mapping[str, str] | None,
    ) -> tuple[str, str] | None:
        if not isinstance(request_metadata, Mapping):
            return None
        route_id = request_metadata.get("avibe_route_id")
        turn_id = request_metadata.get("avibe_turn_id")
        if (
            not isinstance(route_id, str)
            or not route_id.strip()
            or not isinstance(turn_id, str)
            or (turn_id != "" and not turn_id.strip())
        ):
            return None
        return route_id, turn_id

    @staticmethod
    def _register_explicit_turn(
        *,
        key: ScopeKey,
        scope: ProcessScope,
        turn_id: str | None,
        turn_scopes: dict[str, set[ScopeKey]],
    ) -> None:
        if turn_id is None:
            return
        scope.active_turns.add(turn_id)
        turn_scopes.setdefault(turn_id, set()).add(key)

    def credentials(
        self,
        backend: str,
        process_scope: str,
        turn_id: Optional[str],
        *,
        request_scoped: bool = False,
    ) -> str:
        key = self._scope_key(backend, process_scope)
        normalized_turn_id = str(turn_id or "").strip() or None
        with self._lock:
            scope = self._scopes.get(key)
            if scope is None:
                scope = ProcessScope(token=secrets.token_urlsafe(32))
                self._scopes[key] = scope
                self._credentials[scope.token] = GatewayCredential(scope_key=key)

            if backend in {"codex", "opencode"} and request_scoped and not scope.request_scoped:
                for active_turn_id in scope.active_turns:
                    trace = self._traces.get(active_turn_id)
                    if trace is not None and scope.untracked_use:
                        trace.ambiguous = True
                scope.request_scoped = True
                scope.untracked_use = False
                for route_token in scope.route_tokens.values():
                    self._credentials.pop(route_token, None)

            # Explicit native scopes never infer ownership from a sole active
            # turn. HTTP requests carry the route metadata when the process
            # multiplexes more than one Source.
            if backend in {"codex", "opencode"} and scope.request_scoped:
                self._register_explicit_turn(
                    key=key,
                    scope=scope,
                    turn_id=normalized_turn_id,
                    turn_scopes=self._turn_scopes,
                )
                return scope.token

            # Frozen v3 has no discriminator for the shared OpenCode server.
            if normalized_turn_id is None or backend == "opencode":
                scope.untracked_use = True
                for active_turn_id in scope.active_turns:
                    trace = self._traces.get(active_turn_id)
                    if trace is not None:
                        trace.ambiguous = True
                return scope.token

            if scope.active_turns - {normalized_turn_id}:
                overlapping = scope.active_turns | {normalized_turn_id}
                scope.ambiguous_turns.update(overlapping)
                for active_turn_id in overlapping:
                    trace = self._traces.get(active_turn_id)
                    if trace is not None:
                        trace.ambiguous = True
            scope.active_turns.add(normalized_turn_id)
            self._turn_scopes.setdefault(normalized_turn_id, set()).add(key)
            return scope.token

    def authenticates(self, backend: str, token: str) -> bool:
        with self._lock:
            authorized = False
            for candidate, credential in self._credentials.items():
                matches = secrets.compare_digest(candidate, token)
                authorized = authorized or (
                    matches and credential.scope_key[0] == backend
                )
            return authorized

    def credential_scope(self, backend: str, token: str) -> Optional[str]:
        """The process scope a token was minted for, or None when it answers for nothing."""

        with self._lock:
            credential = self._credential(backend, token)
            return credential.scope_key[1] if credential is not None else None

    def _credential(self, backend: str, token: str) -> Optional[GatewayCredential]:
        """Resolve a token to what it answers for; call under `_lock`."""

        credential = self._credentials.get(token)
        if credential is None or credential.scope_key[0] != backend:
            return None
        return credential

    def _route_credential(
        self,
        key: ScopeKey,
        scope: ProcessScope,
        route: PreparedGatewayRoute,
    ) -> str:
        """Return the credential a launch on this route authenticates with.

        One credential per distinct route, not per launch: `authenticates`
        compares against every credential in constant time, so the cost is
        bounded by the routes a process actually uses rather than by how many
        times it is launched. Re-launching the same route is the same routing
        answer and reuses the same credential.
        """

        token = scope.route_tokens.get(route)
        if token is None:
            token = secrets.token_urlsafe(32)
            scope.route_tokens[route] = token
            if not scope.request_scoped:
                self._credentials[token] = GatewayCredential(
                    scope_key=key,
                    route=route,
                )
        return token

    def claim_pinned_identity(
        self, turn_id: Optional[str], source_id: str, identity: str, continuation: bool,
    ) -> bool:
        """Whether a turn's native content may go to this Source under ``identity``; binds the first claim.

        The turn's first claim for a Source binds its identity, and later ones
        must match it. A continuation carries the native items of a response
        already served, so it needs an identity already bound. A request without
        a live turn has none to bind to.
        """

        with self._lock:
            trace = self._traces.get(str(turn_id or "").strip())
            if trace is None:
                return False
            bound = trace.pinned_identities.get(source_id)
            if bound is None:
                if continuation:
                    return False
                trace.pinned_identities[source_id] = identity
                return True
            return bound == identity

    def turn_hosted_tools(self, turn_id: Optional[str]) -> TurnHostedTools | None:
        """The hosted tools a turn's first resolution froze, or None before it has them."""

        normalized = str(turn_id or "").strip()
        if not normalized:
            return None
        with self._lock:
            trace = self._traces.get(normalized)
            return trace.hosted_tools if trace is not None else None

    def turn_opened_at(self, turn_id: Optional[str]) -> float | None:
        with self._lock:
            trace = self._readable_trace(turn_id) if turn_id else None
            return trace.opened_at if trace is not None else None

    def turn_speed(self, turn_id: Optional[str]) -> Optional[str]:
        """The processing tier a turn's latest resolution asked for; None for standard or an untracked turn."""

        normalized = str(turn_id or "").strip()
        if not normalized:
            return None
        with self._lock:
            trace = self._traces.get(normalized)
            return trace.speed if trace is not None else None

    def live_hosted_turn(
        self, *, backend: str, token: str, request_metadata: Mapping[str, str] | None,
    ) -> tuple[str, TurnHostedTools | None] | None:
        """The live turn a request belongs to and the hosted tools it froze; None without a live turn.

        Only the turn the request names, while it holds the credential's route
        and still admits work, is live: a request from a finished, superseded
        or unnamed turn, or from a turn being stopped or finalized, cannot
        start a call.
        """

        with self._lock:
            owner = self._request_turn(backend, token, request_metadata)
            if owner is None:
                return None
            trace = self._traces.get(owner[0])
            return owner[0], trace.hosted_tools if trace is not None else None

    def prepared_gateway_route(
        self,
        *,
        backend: str,
        token: str,
        request_metadata: Mapping[str, str] | None = None,
    ) -> PreparedGatewayRoute | None:
        """Read the immutable launch route, including an explicit route handle."""

        with self._lock:
            credential = self._credential(backend, token)
            if credential is None:
                return None
            if credential.route is not None:
                return credential.route
            explicit = self._explicit_route(
                backend=backend, token=token, request_metadata=request_metadata,
            )
            return explicit[2] if explicit is not None else None

    def _explicit_route(
        self,
        *,
        backend: str,
        token: str,
        request_metadata: Mapping[str, str] | None,
    ) -> tuple[ScopeKey, ProcessScope, PreparedGatewayRoute, str] | None:
        credential = self._credential(backend, token)
        if credential is None:
            return None
        key = credential.scope_key
        scope = self._scopes.get(key)
        if scope is None or not scope.request_scoped:
            return None
        identity = self._request_identity(request_metadata)
        if identity is None:
            return None
        route_id, _turn_id = identity
        route = next(
            (
                candidate
                for candidate, candidate_id in scope.route_tokens.items()
                if candidate_id == route_id
            ),
            None,
        )
        if route is None:
            return None
        return key, scope, route, route_id

    @staticmethod
    def _explicit_turn_owns_route(
        scope: ProcessScope,
        *,
        turn_id: str,
        route: PreparedGatewayRoute,
    ) -> bool:
        return (
            turn_id in scope.active_turns
            and turn_id not in scope.ambiguous_turns
            and turn_id not in scope.routing_conflicts
            and scope.prepared_routes.get(turn_id) == route
        )

    def _request_turn(
        self,
        backend: str,
        token: str,
        request_metadata: Mapping[str, str] | None,
    ) -> tuple[str, ScopeKey] | None:
        """The live turn one gateway request on a route credential belongs to; call under `_lock`.

        Vibey names its turn on every request (``VIBEY_TURN_HEADER``), because
        its credential answers for a route that later turns of the session
        reuse: the named turn owns the request only while it holds that route
        and still admits work, so a request from a finished turn is never
        credited to its successor. Other credential-bound clients name no
        turn, and their sole live turn is inferred.
        """

        if backend != "vibey":
            return self._exact_turn(backend, token)
        turn_id = self._named_route_turn(backend, token, request_metadata)
        if turn_id is None:
            return None
        trace = self._traces.get(turn_id)
        if trace is not None and (trace.ambiguous or trace.admission_closed):
            return None
        return turn_id, self._credential(backend, token).scope_key

    def _named_route_turn(
        self,
        backend: str,
        token: str,
        request_metadata: Mapping[str, str] | None,
    ) -> str | None:
        """The turn a request names, if it holds the request credential's route; call under `_lock`."""

        credential = self._credential(backend, token)
        scope = self._scopes.get(credential.scope_key) if credential is not None else None
        turn_id = request_metadata.get("avibe_turn_id") if isinstance(request_metadata, Mapping) else None
        if (
            scope is None
            or credential.route is None
            or not isinstance(turn_id, str)
            or not self._explicit_turn_owns_route(scope, turn_id=turn_id, route=credential.route)
        ):
            return None
        return turn_id

    def retire_scope(
        self,
        backend: str,
        process_scope: str,
        *,
        terminal_turn_id: Optional[str] = None,
    ) -> None:
        """Invalidate a process credential when its owning runtime is evicted."""

        key = self._scope_key(backend, process_scope)
        normalized_terminal_turn_id = str(terminal_turn_id or "").strip()
        with self._lock:
            scope = self._scopes.pop(key, None)
            if scope is None:
                return
            self._credentials.pop(scope.token, None)
            for route_token in scope.route_tokens.values():
                self._credentials.pop(route_token, None)
            for turn_id in scope.active_turns:
                trace = self._traces.get(turn_id)
                terminal_is_exact = (
                    trace is not None
                    and (
                        scope.request_scoped or scope.active_turns == {turn_id}
                    )
                    and (
                        turn_id == normalized_terminal_turn_id
                        or trace.admission_closed
                    )
                    and not trace.ambiguous
                    and not scope.untracked_use
                    and turn_id not in scope.ambiguous_turns
                    and bool(trace.failed_attempts or trace.terminal_error or (trace.admission_closed and trace.served))
                )
                if terminal_is_exact:
                    turn_scopes = self._turn_scopes.get(turn_id)
                    if turn_scopes is not None:
                        turn_scopes.discard(key)
                elif trace is not None:
                    trace.ambiguous = True

    def _exact_turn(self, backend: str, token: str) -> tuple[str, ScopeKey] | None:
        credential = self._credential(backend, token)
        if credential is None:
            return None
        key = credential.scope_key
        scope = self._scopes.get(key)
        if scope is None or scope.request_scoped:
            return None
        if scope.untracked_use or len(scope.active_turns) != 1:
            for turn_id in scope.active_turns:
                trace = self._traces.get(turn_id)
                if trace is not None:
                    trace.ambiguous = True
            return None
        turn_id = next(iter(scope.active_turns))
        if turn_id in scope.ambiguous_turns:
            return None
        trace = self._traces.get(turn_id)
        if trace is not None and (trace.ambiguous or trace.admission_closed):
            return None
        return turn_id, key

    def _trusted_turn(
        self,
        *,
        backend: str,
        token: str,
        turn_id: str,
    ) -> tuple[str, ScopeKey] | None:
        """Resolve a dispatcher-owned turn without HTTP turn inference."""

        credential = self._credential(backend, token)
        if credential is None:
            return None
        key = credential.scope_key
        scope = self._scopes.get(key)
        if scope is None:
            return None
        if scope.request_scoped:
            if turn_id not in scope.active_turns or turn_id in scope.ambiguous_turns:
                return None
            trace = self._traces.get(turn_id)
            if trace is not None and (trace.ambiguous or trace.admission_closed):
                return None
            return turn_id, key
        exact = self._exact_turn(backend, token)
        return exact if exact is not None and exact[0] == turn_id else None

    def begin_gateway_request(
        self,
        *,
        backend: str,
        token: str,
        requested_model_id: str,
        request_metadata: Mapping[str, str] | None = None,
    ) -> Optional[str]:
        with self._lock:
            exact = self._request_turn(backend, token, request_metadata)
            if exact is None:
                return None
            turn_id, key = exact
            trace = self._traces.get(turn_id)
            if trace is None:
                trace = TurnTrace(
                    turn_id=turn_id,
                    agent=key[0],
                    requested_model_id=requested_model_id,
                    scope_key=key,
                )
                self._traces[turn_id] = trace
            elif (
                trace.gateway_request_model_id is not None
                and requested_model_id not in {
                    trace.gateway_request_model_id,
                    trace.gateway_model_id,
                }
            ):
                trace.ambiguous = True
                self._scopes[key].ambiguous_turns.add(turn_id)
                return None
            return turn_id

    def _register_prepared_gateway_route(
        self,
        *,
        scope: ProcessScope,
        turn_id: str,
        route: PreparedGatewayRoute,
    ) -> bool:
        existing = scope.prepared_routes.get(turn_id)
        if existing is not None and existing != route:
            scope.prepared_routes.pop(turn_id, None)
            scope.routing_conflicts.add(turn_id)
            return False
        if turn_id in scope.routing_conflicts:
            return False
        scope.prepared_routes[turn_id] = route
        return True

    def _record_prepared_gateway_trace(
        self,
        *,
        key: ScopeKey,
        scope: ProcessScope,
        turn_id: str,
        route: PreparedGatewayRoute,
        hosted_tools: TurnHostedTools | None = None,
        speed: Optional[str] = None,
    ) -> bool:
        trace = self._traces.setdefault(
            turn_id,
            TurnTrace(
                turn_id=turn_id,
                agent=key[0],
                requested_model_id=route.requested_model_id,
                scope_key=key,
            ),
        )
        if (
            trace.requested_model_id != route.requested_model_id
            or (
                trace.gateway_source_id is not None
                and trace.gateway_source_id != route.source_id
            )
            or (
                trace.gateway_request_model_id is not None
                and trace.gateway_request_model_id
                != route.gateway_request_model_id
            )
            or (
                trace.gateway_model_id is not None
                and trace.gateway_model_id != route.resolved_model_id
            )
        ):
            trace.ambiguous = True
            scope.ambiguous_turns.add(turn_id)
            return False
        trace.gateway_source_id = route.source_id
        trace.gateway_request_model_id = route.gateway_request_model_id
        trace.gateway_model_id = route.resolved_model_id
        if trace.hosted_tools is None:
            trace.hosted_tools = hosted_tools
        trace.speed = speed
        return True

    def prepare_gateway_turn(
        self,
        *,
        backend: str,
        token: str,
        turn_id: Optional[str] = None,
        requested_model_id: str,
        resolved_model_id: str,
        source_id: str,
        via_mapping: bool,
        gateway_request_model_id: str | None = None,
        primary_origin: HopOrigin | None = None,
        primary_identity: str | None = None,
        routing_effort: str | None = None,
        hosted_tools: TurnHostedTools | None = None,
        speed: str | None = None,
    ) -> str:
        """Register a route and return its legacy credential or explicit handle.

        ``hosted_tools`` is what a Vibey turn's first resolution froze, and the
        turn keeps the first it is given. ``speed`` is the processing tier this
        resolution asks for, and the turn's next requests run at the latest.
        """

        with self._lock:
            credential = self._credential(backend, token)
            if credential is None:
                return token
            key = credential.scope_key
            scope = self._scopes.get(key)
            if scope is None:
                return token
            normalized_turn_id = str(turn_id or "").strip()
            request_model_id = gateway_request_model_id or resolved_model_id
            prepared = PreparedGatewayRoute(
                requested_model_id=requested_model_id,
                resolved_model_id=resolved_model_id,
                source_id=source_id,
                gateway_request_model_id=request_model_id,
                routing_effort=routing_effort,
                primary_origin=primary_origin,
                primary_identity=(
                    primary_identity
                    if isinstance(primary_identity, str)
                    else primary_origin.identity if primary_origin is not None else ""
                ),
            )

            if scope.request_scoped:
                launch_token = self._route_credential(key, scope, prepared)
                if (
                    normalized_turn_id
                    and normalized_turn_id in scope.active_turns
                ):
                    self._register_prepared_gateway_route(
                        scope=scope,
                        turn_id=normalized_turn_id,
                        route=prepared,
                    )
                    self._record_prepared_gateway_trace(
                        key=key,
                        scope=scope,
                        turn_id=normalized_turn_id,
                        route=prepared,
                        hosted_tools=hosted_tools,
                        speed=speed,
                    )
                return launch_token

            if normalized_turn_id:
                if normalized_turn_id not in scope.active_turns:
                    return token
                route_turn_id = normalized_turn_id
            else:
                exact = self._exact_turn(backend, token)
                if exact is None:
                    if backend == "vibey":
                        # A consumer launch without a tracked turn still needs
                        # its alias and primary origin bound to this credential.
                        return self._route_credential(key, scope, prepared)
                    return token
                route_turn_id = exact[0]
            existing = scope.prepared_routes.get(route_turn_id)
            if backend == "vibey" and existing is not None and existing != prepared:
                trace = self._readable_trace(route_turn_id, backend)
                if (
                    trace is None
                    or trace.gateway_requests
                    or trace.pending_attempts
                    or trace.recovery_requests
                ):
                    raise PreparedGatewayRouteConflict("Vibey route is still owned")
                # Keep the turn's attempt history and outcome. Only the launch
                # snapshot changes; old credentials can route but cannot claim
                # this newly prepared identity. The snapshot's model changes
                # with it when the turn's Session moved to another model
                # between two requests, so the turn's record names the model
                # it asked for last.
                scope.prepared_routes.pop(route_turn_id)
                trace.requested_model_id = requested_model_id
                trace.gateway_source_id = None
                trace.gateway_request_model_id = None
                trace.gateway_model_id = None
            launch_token = self._route_credential(key, scope, prepared)
            self._register_prepared_gateway_route(
                scope=scope,
                turn_id=route_turn_id,
                route=prepared,
            )
            exact = self._exact_turn(backend, token)
            if exact is None or exact[0] != route_turn_id:
                return launch_token
            self._record_prepared_gateway_trace(
                key=key,
                scope=scope,
                turn_id=route_turn_id,
                route=prepared,
                hosted_tools=hosted_tools,
                speed=speed,
            )
            return launch_token

    def gateway_request_metadata(
        self,
        *,
        backend: str,
        token: str,
        turn_id: Optional[str],
        route: PreparedGatewayRoute | None = None,
    ) -> dict[str, str]:
        """Return a registered route, with an empty turn for untracked callers."""

        normalized_turn_id = str(turn_id or "").strip()
        with self._lock:
            credential = self._credential(backend, token)
            if credential is None:
                return {}
            scope = self._scopes.get(credential.scope_key)
            if (
                scope is None
                or not scope.request_scoped
            ):
                return {}
            if normalized_turn_id:
                if (
                    normalized_turn_id not in scope.active_turns
                    or normalized_turn_id in scope.routing_conflicts
                ):
                    return {}
                prepared = scope.prepared_routes.get(normalized_turn_id)
                if route is not None and route != prepared:
                    return {}
                route = prepared
            if route is None:
                return {}
            route_id = scope.route_tokens.get(route)
            if route_id is None:
                return {}
            return {
                "avibe_route_id": route_id,
                "avibe_turn_id": normalized_turn_id,
            }

    def claim_gateway_request(
        self,
        *,
        backend: str,
        token: str,
        prepared_turn_id: Optional[str],
        request_id: str = TURN_REQUEST,
        gateway_model_id: str,
        request_metadata: Mapping[str, str] | None = None,
    ) -> GatewayRouting:
        """Route one gateway request and settle its attribution atomically.

        Where the request goes, whether a live turn owns it, and whether the
        attempt already opened for that turn still stands are one decision
        about one request, so they are made in one critical section. Split
        across two, a turn rotation lands in between: the turn that becomes
        the sole live one is then told a model it never asked for arrived on
        its token, which marks it ambiguous and drops the provenance of the
        request it goes on to make itself.

        The nested calls below re-enter `_lock`, which is an `RLock` for
        exactly this reason — reusing the two public mutators keeps one
        implementation of each rather than a `_locked` twin to keep in sync.
        """

        with self._lock:
            caller_model_id, claimed = self._route_gateway_model(
                backend=backend,
                token=token,
                gateway_model_id=gateway_model_id,
                request_metadata=request_metadata,
            )
            if prepared_turn_id is None:
                return GatewayRouting(caller_model_id, None)
            credential = self._credential(backend, token)
            scope = (
                self._scopes.get(credential.scope_key)
                if credential is not None
                else None
            )
            if scope is not None and scope.request_scoped:
                trace = self._traces.get(prepared_turn_id)
                if (
                    claimed
                    and trace is not None
                    and not trace.ambiguous
                    and request_id in trace.pending_attempts
                ):
                    # Admission may close after this request opened. Its
                    # ownership remains valid through the bounded drain.
                    return GatewayRouting(caller_model_id, prepared_turn_id)
                self.clear_prepared_attempt(
                    prepared_turn_id,
                    request_id=request_id,
                )
                return GatewayRouting(caller_model_id, None)
            if claimed:
                trace = self._traces.get(prepared_turn_id)
                if (
                    trace is not None
                    and trace.admission_closed
                    and not trace.ambiguous
                    and request_id in trace.pending_attempts
                    and gateway_model_id in {trace.gateway_request_model_id, trace.gateway_model_id}
                ):
                    # This request acquired its identity before the FSM closed
                    # admission; completing its body parse is not a new claim.
                    return GatewayRouting(caller_model_id, prepared_turn_id)
                owner = self.begin_gateway_request(
                    backend=backend,
                    token=token,
                    requested_model_id=gateway_model_id,
                    request_metadata=request_metadata,
                )
                if owner != prepared_turn_id:
                    owner = None
                return GatewayRouting(caller_model_id, owner)
            # Routing was answered from this request's own credential, so no
            # live turn owns it and its own turn has already settled — there
            # is nothing left to attribute it to. The attempt armed for the
            # live turn on the way in therefore has to be given back: left
            # behind, it settles that turn as having canceled or interrupted a
            # Hub attempt it never made. It cannot be armed later instead,
            # because `fail` runs before this call and needs a turn to fail.
            self.clear_prepared_attempt(prepared_turn_id, request_id=request_id)
            return GatewayRouting(caller_model_id, None)

    def _route_gateway_model(
        self,
        *,
        backend: str,
        token: str,
        gateway_model_id: str,
        request_metadata: Mapping[str, str] | None = None,
    ) -> tuple[Optional[str], bool]:
        """Resolve where this gateway request goes; call under `_lock`.

        Routing is a property of the credential, not of the turn windows that
        happen to be open. The credential was minted for one route when the
        process was launched, so it answers for that route for as long as the
        process lives — through CLI tool loops, agent-initiated turns, and
        transport retries, none of which arrive inside a dispatched-turn
        window.

        Returns the caller model to route by, and whether a live turn claims
        it and may therefore be credited with the request.
        """

        credential = self._credential(backend, token)
        if credential is None:
            return None, False
        scope = self._scopes.get(credential.scope_key)
        if scope is None:
            return None, False
        if scope.request_scoped:
            explicit = self._explicit_route(
                backend=backend,
                token=token,
                request_metadata=request_metadata,
            )
            if explicit is None:
                return None, False
            _key, _scope, route, _route_id = explicit
            # An explicit handle proves which process holds it and which turn
            # it was minted for. It deliberately does not fix the model. A
            # dispatched turn names another of Avibe's own models as a matter
            # of course, and Codex always does at a model change: it
            # re-serialises the thread under the OUTGOING model before the
            # first turn on the new one, so that hop arrives on the new turn's
            # handle carrying the old id. Refusing it here strands the thread
            # for good — the re-serialisation never lands, so every later turn
            # repeats it and fails the same way. Whether Avibe configured the
            # named model is resolution's question, not routing's: the caller
            # model below reaches `effective_model_route`, which serves only
            # ids already in this agent's menu and returns an empty route for
            # anything else. Answering it a second time here would duplicate
            # that authority and report an unconfigured model as an
            # incompatible request.
            if gateway_model_id == route.gateway_request_model_id:
                # The one id that proves a request is on its own route: what
                # Avibe told this launch to send. The route's upstream target
                # proves nothing, because menu ids and upstream ids are
                # separate namespaces that may be spelled the same — reading
                # that spelling as this route's would send the outgoing
                # model's re-serialisation down the new route, to another
                # source under another model. Where no distinct id was minted
                # the two coincide, and this one comparison covers both.
                caller_model_id = route.requested_model_id
            else:
                caller_model_id = gateway_model_id
            identity = self._request_identity(request_metadata)
            assert identity is not None
            _route_id, turn_id = identity
            if turn_id in scope.active_turns:
                if not self._explicit_turn_owns_route(
                    scope,
                    turn_id=turn_id,
                    route=route,
                ):
                    return None, False
                return caller_model_id, True
            # Completed turn IDs are intentionally not retained. A valid
            # process-owned route handle can route a late continuation, but it
            # cannot claim a newer active turn.
            return caller_model_id, False
        route = credential.route
        if route is None:
            # No route was known when this credential was minted: the shared
            # OpenCode server, and any launch Avibe did not map. There the
            # wire model id really is the route key, because one credential
            # serves every model the process may name.
            return (gateway_model_id if scope.untracked_use else None), False
        if gateway_model_id not in {
            route.gateway_request_model_id,
            route.resolved_model_id,
        }:
            # This credential was minted for one route, and the route knows
            # both model ids a request on it may legitimately name: the id the
            # launch was told to send, and the resolved upstream id a backend
            # started before that became explicit still sends. A request for
            # anything else belongs to no route the process was launched on —
            # a CLI naming its own model, most often — and answering it from
            # some other route would be exactly the aliasing this credential
            # exists to prevent. Accepting both ids cannot alias here: the
            # credential already named the route, so there is no second route
            # for the legacy id to be confused with.
            return None, False
        # A live turn claims this request when it prepared this same route.
        # The whole route must match, not just the upstream model: two routes
        # can resolve to one upstream model id, and crediting a turn for a
        # request that belongs to the other one is how a turn ends up
        # ambiguous over a model it never asked for.
        claimed = (
            self._named_route_turn(backend, token, request_metadata) is not None
            if backend == "vibey"
            else any(
                prepared == route and turn_id in scope.active_turns
                for turn_id, prepared in scope.prepared_routes.items()
            )
        )
        return route.requested_model_id, claimed

    def gateway_terminalizer(
        self,
        *,
        backend: str,
        token: str,
        request_metadata: Mapping[str, str] | None = None,
    ) -> GatewayTurnTerminalizer:
        return GatewayTurnTerminalizer(
            self,
            backend=backend,
            token=token,
            request_metadata=request_metadata,
        )

    def _open_prepared_gateway_turn(
        self,
        *,
        backend: str,
        token: str,
        request_id: str = TURN_REQUEST,
        request_metadata: Mapping[str, str] | None = None,
    ) -> Optional[str]:
        """Arm the launch identity for one gateway request.

        The identity is filed under this request, so arming it can neither
        displace nor be displaced by a concurrent request on the same turn.
        Arming has to happen here, before any model id is read, because a
        request can fail on its parameters before it ever names a model and
        that failure still needs a turn to land on.
        """

        with self._lock:
            credential = self._credential(backend, token)
            scope = (
                self._scopes.get(credential.scope_key)
                if credential is not None
                else None
            )
            if scope is not None and scope.request_scoped:
                explicit = self._explicit_route(
                    backend=backend,
                    token=token,
                    request_metadata=request_metadata,
                )
                if explicit is None:
                    return None
                _key, scope, route, _route_id = explicit
                identity = self._request_identity(request_metadata)
                assert identity is not None
                _route_id, turn_id = identity
                if not self._explicit_turn_owns_route(
                    scope,
                    turn_id=turn_id,
                    route=route,
                ):
                    return None
                trace = self._traces.get(turn_id)
                if (
                    trace is None
                    or trace.ambiguous
                    or trace.admission_closed
                    or trace.gateway_source_id is None
                    or trace.gateway_model_id is None
                ):
                    return None
                trace.pending_attempts[request_id] = AttemptIdentity(
                    source_id=trace.gateway_source_id,
                    resolved_model_id=trace.gateway_model_id,
                    channel="hub",
                )
                return turn_id

            exact = self._request_turn(backend, token, request_metadata)
            if exact is None:
                return None
            turn_id, _ = exact
            trace = self._traces.get(turn_id)
            if (
                trace is None
                or trace.gateway_source_id is None
                or trace.gateway_model_id is None
            ):
                return None
            if backend == "vibey":
                trace.gateway_requests.add(request_id)
            trace.pending_attempts[request_id] = AttemptIdentity(
                source_id=trace.gateway_source_id,
                resolved_model_id=trace.gateway_model_id,
                channel="hub",
            )
            return turn_id

    def close_gateway_request(self, turn_id: str | None, *, request_id: str) -> None:
        """Release request lifetime independently of its last attempt outcome."""

        with self._lock:
            trace = self._traces.get(turn_id)
            if trace is not None:
                trace.gateway_requests.discard(request_id)

    def clear_prepared_attempt(
        self,
        turn_id: Optional[str],
        *,
        request_id: str = TURN_REQUEST,
    ) -> None:
        """Remove one request's launch identity when it never invokes.

        Only this request's own entry is removed. A peer awaiting an upstream
        result keeps its identity, which is the whole point of filing attempts
        per request: `finish_attempt` reconstructs nothing from an empty
        entry, so taking a peer's would lose its provenance for good.
        """

        if turn_id is None:
            return
        with self._lock:
            trace = self._traces.get(turn_id)
            if trace is None or trace.outcome_frozen:
                return
            identity = trace.pending_attempts.get(request_id)
            if identity is not None and identity.channel == "hub":
                trace.pending_attempts.pop(request_id, None)

    def _terminalize_gateway_exit(
        self,
        turn_id: Optional[str],
        *,
        request_id: str = TURN_REQUEST,
        reason: Literal[
            "invalid_parameter",
            "protocol_error",
            "engine_down",
        ] = "protocol_error",
        stream_started: bool,
        force: bool = False,
        local_error_detail: str | None = None,
        response_correlation_ids: tuple[tuple[str, str], ...] = (),
    ) -> None:
        if turn_id is None:
            return
        with self._lock:
            trace = self._traces.get(turn_id)
            if trace is None or trace.ambiguous or trace.outcome_frozen:
                return
            if not force and (
                trace.served is not None
                or trace.terminal_error is not None
                or trace.model_supply_state is not None
                or (
                    trace.pending_attempts.get(request_id) is None
                    and bool(trace.failed_attempts)
                )
            ):
                return
            trace.model_output_possible |= stream_started
            if reason == "engine_down":
                # The engine, not one request, is what went down. Preserve
                # correlation facts when a later forced finalization repeats
                # this same terminalization without another response.
                previous_ids = ()
                if isinstance(trace.terminal_error, dict) and trace.terminal_error.get("reason") == reason:
                    previous = trace.terminal_error.get("response_correlation_ids")
                    if isinstance(previous, list):
                        previous_ids = tuple(
                            (item.get("header"), item.get("value"))
                            for item in previous
                            if isinstance(item, Mapping)
                        )
                correlation_payload = _response_correlation_payload(response_correlation_ids)
                if not correlation_payload:
                    correlation_payload = _response_correlation_payload(previous_ids)
                trace.pending_attempts.clear()
                trace.served = None
                trace.model_supply_state = None
                trace.blockers = []
                trace.ending_quota_cut = None
                trace.terminal_error = {
                    "source_id": None,
                    "configured_model_id": None,
                    "channel": None,
                    "reason": reason,
                    "stream_started": stream_started,
                    **({"local_error_detail": local_error_detail} if local_error_detail else {}),
                    **correlation_payload,
                }
                return
            if self._peer_request_open(trace, request_id):
                trace.pending_attempts.pop(request_id, None)
                return
            identity = trace.pending_attempts.get(request_id)
            if identity is None and (
                trace.gateway_source_id is not None
                and trace.gateway_model_id is not None
            ):
                identity = AttemptIdentity(
                    source_id=trace.gateway_source_id,
                    resolved_model_id=trace.gateway_model_id,
                    channel="hub",
                )
            if identity is None or identity.channel != "hub":
                return
            trace.pending_attempts.pop(request_id, None)
            trace.served = None
            trace.ending_quota_cut = None
            trace.terminal_error = {
                **identity.payload(),
                "reason": reason,
                "stream_started": stream_started,
            }

    def begin_native_attempt(
        self,
        *,
        backend: str,
        process_scope: str,
        turn_id: Optional[str],
        requested_model_id: str,
        source_id: str,
        resolved_model_id: str,
        via_mapping: bool,
    ) -> None:
        if backend == "vibey":
            raise ValueError("vibey attempts require the hub channel")
        token = self.credentials(backend, process_scope, turn_id)
        normalized_turn_id = str(turn_id or "").strip()
        if not normalized_turn_id:
            return
        with self._lock:
            exact = self._trusted_turn(
                backend=backend,
                token=token,
                turn_id=normalized_turn_id,
            )
            if exact is None or exact[0] != normalized_turn_id:
                return
            trace = self._traces.setdefault(
                normalized_turn_id,
                TurnTrace(
                    turn_id=normalized_turn_id,
                    agent=exact[1][0],
                    requested_model_id=requested_model_id,
                    scope_key=exact[1],
                ),
            )
            # A native turn is one request by construction, but the Hub cannot
            # prove it gave the backend no output.
            trace.model_output_possible = True
            trace.ending_quota_cut = None
            trace.pending_attempts[TURN_REQUEST] = AttemptIdentity(
                source_id=source_id,
                resolved_model_id=resolved_model_id,
                channel="native_cli",
            )

    def mark_no_candidate(
        self,
        *,
        backend: str,
        process_scope: str,
        turn_id: Optional[str],
        requested_model_id: str,
        supply_state: SupplyState,
        blockers: Iterable[ExactHopBlocker] = (),
    ) -> None:
        token = self.credentials(backend, process_scope, turn_id)
        normalized_turn_id = str(turn_id or "").strip()
        if not normalized_turn_id:
            return
        with self._lock:
            exact = self._trusted_turn(
                backend=backend,
                token=token,
                turn_id=normalized_turn_id,
            )
            if exact is None or exact[0] != normalized_turn_id:
                return
            trace = self._traces.setdefault(
                normalized_turn_id,
                TurnTrace(
                    turn_id=normalized_turn_id,
                    agent=exact[1][0],
                    requested_model_id=requested_model_id,
                    scope_key=exact[1],
                ),
            )
            # The model that had no candidate: a Vibey turn may ask for another
            # model than the one its earlier requests ran on.
            trace.requested_model_id = requested_model_id
            trace.model_supply_state = supply_state
            trace.blockers = [blocker.payload() for blocker in blockers]
            # A refused launch is the Turn's new ending. A route that waits out
            # a quota is launched through the gateway instead, so it is never a cut.
            trace.ending_quota_cut = None

    def mark_gateway_no_candidate(
        self,
        turn_id: Optional[str],
        supply_state: SupplyState,
        blockers: Iterable[ExactHopBlocker] = (),
        *,
        request_id: str = TURN_REQUEST,
    ) -> None:
        if turn_id is None:
            return
        with self._lock:
            trace = self._traces.get(turn_id)
            if trace is not None and not trace.outcome_frozen:
                # Only this request found nothing to call.
                if self._peer_request_open(trace, request_id):
                    trace.pending_attempts.pop(request_id, None)
                    return
                trace.pending_attempts.pop(request_id, None)
                trace.served = None
                trace.terminal_error = None
                trace.ending_quota_cut = None
                trace.model_supply_state = supply_state
                trace.blockers = [blocker.payload() for blocker in blockers]

    def record_turn_outcome(
        self,
        turn_id: Optional[str],
        turn_outcome: TurnOutcomeProjectionInput | None,
    ) -> None:
        if turn_id is None:
            return
        with self._lock:
            trace = self._traces.get(turn_id)
            if trace is not None and not trace.outcome_frozen:
                trace.terminal_outcome = _with_words_already_heard(turn_outcome, trace.terminal_outcome)
                trace.ending_quota_cut = None
                trace.ending_quota_cut = quota_cut_or_none(
                    lambda: (
                        turn_outcome.quota_cut
                        if turn_outcome is not None and is_quota_cut_ending(turn_outcome)
                        else None
                    ),
                    context=f"turn={turn_id}",
                )

    def commit_gateway_exit(
        self,
        turn_id: Optional[str],
        *,
        request_id: str,
        stream_started: bool,
        turn_outcome: TurnOutcomeProjectionInput | None = None,
        has_outcome: bool = False,
        no_candidate: tuple[SupplyState, tuple[ExactHopBlocker, ...]] | None = None,
        fail_reason: Literal["invalid_parameter", "protocol_error"] | None = None,
    ) -> None:
        """Commit one gateway request's whole exit under one lock.

        Beside an open peer the exit drops only this request's identity, so
        one exit is either wholly this request's or wholly the turn's.
        """

        if turn_id is None:
            return
        with self._lock:
            trace = self._traces.get(turn_id)
            if trace is None:
                return
            if self._peer_request_open(trace, request_id):
                if not trace.outcome_frozen:
                    trace.pending_attempts.pop(request_id, None)
                return
            if no_candidate is not None:
                self.mark_gateway_no_candidate(turn_id, no_candidate[0], no_candidate[1], request_id=request_id)
            if fail_reason is not None:
                self._terminalize_gateway_exit(
                    turn_id, request_id=request_id, reason=fail_reason,
                    stream_started=stream_started, force=True,
                )
            if has_outcome:
                self.record_turn_outcome(turn_id, turn_outcome)
                if (
                    turn_outcome is not None and turn_outcome.discriminator == "streamed_fallback"
                    and not quota_cut_or_none(lambda: self._surfaced_by(trace, request_id), context=f"turn={turn_id}")
                ):
                    # A later request (served, or ended on its own error) replaced
                    # this stream's terminal error while it was still settling.
                    trace.ending_quota_cut = None

    def begin_attempt(
        self,
        turn_id: Optional[str],
        *,
        source_id: str,
        resolved_model_id: str,
        channel: SupplyChannel,
        via_mapping: bool,
        stripped_reasoning_efforts: tuple[str, ...] = (),
        declared_reasoning_efforts: tuple[str, ...] = (),
        request_id: str = TURN_REQUEST,
        origin: HopOrigin | None = None,
    ) -> None:
        if turn_id is None:
            return
        with self._lock:
            trace = self._traces.get(turn_id)
            if trace is None or trace.outcome_frozen:
                return
            if trace.agent == "vibey" and channel != "hub":
                raise ValueError("vibey attempts require the hub channel")
            # A newly admitted attempt supersedes earlier request/supply
            # terminal facts, not completed fallback history. Otherwise an
            # interrupted successor would be blamed on the preceding request.
            trace.model_supply_state = None
            trace.blockers = []
            trace.terminal_error = None
            trace.terminal_outcome = None
            trace.ending_quota_cut = None
            trace.pending_attempts[request_id] = AttemptIdentity(
                source_id=source_id,
                resolved_model_id=resolved_model_id,
                channel=channel,
                stripped_reasoning_efforts=stripped_reasoning_efforts,
                declared_reasoning_efforts=declared_reasoning_efforts,
                origin=origin,
            )

    def fail_native_attempt(
        self,
        turn_id: Optional[str],
        *,
        reason: ResolutionReason,
    ) -> None:
        """Convert an observed native terminal failure into a failed attempt."""

        normalized = str(turn_id or "").strip()
        if not normalized:
            return
        with self._lock:
            trace = self._traces.get(normalized)
            identity = (
                trace.pending_attempts.get(TURN_REQUEST)
                if trace is not None
                else None
            )
            if trace is None or trace.outcome_frozen or identity is None or identity.channel != "native_cli":
                return
            trace.pending_attempts.pop(TURN_REQUEST, None)
            trace.served = None
            trace.terminal_error = None
            trace.ending_quota_cut = None
            trace.failed_attempts.append(
                {**identity.payload(), "reason": reason}
            )

    @staticmethod
    def _peer_request_open(trace: TurnTrace, request_id: str) -> bool:
        """Whether another request of this turn is still open.

        Every gateway request arms an identity on arrival, so this covers a
        peer that is waiting as well as one awaiting its upstream result. A
        request ending beside it records only its own exit: the turn settles
        on whichever request ends last.
        """

        return any(key != request_id for key in trace.pending_attempts)

    def fail_hub_attempt(
        self,
        turn_id: Optional[str],
        *,
        error_kind: str | None = None,
        diagnostic: str | None = None,
        local_error_detail: str | None = None,
    ) -> None:
        """Record the backend's terminal failure of a turn the gateway did not end.

        The record holds only what the backend reported: its typed kind and its
        sanitized diagnostic. The backend cannot see the failing request's
        phase, so ``stream_started`` stays unknown.
        """

        normalized = str(turn_id or "").strip()
        if not normalized:
            return
        # Native backends may include credentialed URLs or Basic auth in their
        # transport diagnostic. Redact those before the shared display bound;
        # redacting only upstream-style labeled keys is insufficient here.
        detail = bounded_diagnostic_detail(redact_provider_text(diagnostic or ""))
        with self._lock:
            trace = self._traces.get(normalized)
            if trace is None or trace.outcome_frozen:
                return
            if self.terminal_projection(normalized, backend=trace.agent) is not None:
                # The native failure is reporting the gateway's completed
                # failure, not rejecting content that the gateway served.
                # Protect that acknowledged terminal while retaining its copy
                # for callers that read it after reporting backend failure.
                trace.outcome_frozen = "backend_failure"
                return
            if trace.terminal_error is not None and not trace.pending_attempts:
                # The same for a completed failure that has no copy. A request
                # still open after it would supersede it, but none is.
                trace.outcome_frozen = "backend_failure"
                return
            identity = trace.pending_attempt
            payload = (
                identity.payload()
                if identity is not None and identity.channel == "hub"
                else trace.served
            )
            if payload is not None:
                # A backend_error describes the backend's own report, not the
                # earlier gateway response that the backend rejected. The
                # response-only correlation facts are therefore not valid on
                # this terminal variant and must not cross its schema boundary.
                payload = {
                    key: value for key, value in payload.items()
                    if key != "response_correlation_ids"
                }
            if payload is None or payload.get("channel") != "hub":
                return
            # The backend rejected the turn's result, not one request's.
            # A callback without an attributed payload must not freeze out
            # gateway evidence that has yet to arrive.
            trace.outcome_frozen = "backend_failure"
            trace.pending_attempts.clear()
            trace.served = None
            # The backend's own failure replaces whatever ended an earlier request.
            trace.ending_quota_cut = None
            trace.terminal_error = {
                **payload,
                "reason": "backend_error",
                "stream_started": None,
                **(
                    {"error_kind": error_kind}
                    if isinstance(error_kind, str) and _BACKEND_ERROR_KIND.fullmatch(error_kind)
                    else {}
                ),
                **({"backend_error_detail": detail} if detail else {}),
                **({'local_error_detail': local_error_detail} if local_error_detail else {}),
            }

    def finish_attempt(
        self,
        turn_id: Optional[str],
        *,
        outcome: RawCallOutcome,
        decision: ResolutionDecision,
        request_id: str = TURN_REQUEST,
    ) -> None:
        if turn_id is None:
            return
        if decision.error_code == "engine_down":
            self._terminalize_gateway_exit(
                turn_id,
                request_id=request_id,
                reason="engine_down",
                stream_started=outcome.stream_started,
                local_error_detail=format_os_errno(outcome.os_errno),
                response_correlation_ids=outcome.response_correlation_ids,
                force=True,
            )
            return
        with self._lock:
            trace = self._traces.get(turn_id)
            identity = (
                trace.pending_attempts.get(request_id) if trace is not None else None
            )
            if trace is None or trace.outcome_frozen or identity is None:
                return
            trace.pending_attempts.pop(request_id, None)
            trace.model_output_possible |= outcome.stream_started or decision.action == "return"
            # A settled attempt precedes its request's terminal projection, which sets this again.
            trace.ending_quota_cut = None
            if decision.action == "return":
                trace.served = {
                    **identity.payload(),
                    **_response_correlation_payload(outcome.response_correlation_ids),
                }
                trace.terminal_error = None
                return
            # The engine client already redacted and bounded this text.
            detail = {
                "upstream_detail": outcome.upstream_detail
            } if outcome.upstream_detail else {}
            detail.update(_response_correlation_payload(outcome.response_correlation_ids))
            if outcome.upstream_policy_code in UPSTREAM_POLICY_CODES:
                # Preserve the exact refusal even when routing classified the attempt by
                # its generic envelope type (or by HTTP status when the type was absent).
                detail["upstream_error_code"] = outcome.upstream_policy_code
                if outcome.error_type in UPSTREAM_MACHINE_ERROR_CODES:
                    detail["upstream_error_type"] = outcome.error_type
            logger.warning(
                "Model Hub attempt failed turn=%s source=%s model=%s http_status=%s reason=%s "
                "stream_started=%s detail=%s",
                turn_id, identity.source_id, identity.resolved_model_id, outcome.http_status,
                decision.reason or decision.error_code, outcome.stream_started, outcome.upstream_detail,
            )
            if decision.action == "fallback" and decision.reason is not None:
                if decision.reason == "model_unavailable" and "upstream_error_code" not in detail:
                    codes = machine_error_codes(outcome)
                    observed = next((code for code in codes if code in MODEL_UNAVAILABLE_CODES), None) or next(
                        (code for code in codes if code in UPSTREAM_MACHINE_ERROR_CODES), None)
                    if observed:
                        detail["upstream_error_code"] = observed
                trace.failed_attempts.append(
                    {
                        **identity.payload(), "reason": decision.reason,
                        **({"http_status": outcome.http_status} if type(outcome.http_status) is int and 100 <= outcome.http_status <= 599 else {}),
                        **detail,
                    }
                )
                return
            if decision.action == "surface":
                if "upstream_error_code" not in detail:
                    observed_codes = machine_error_codes(outcome)
                    detail["upstream_error_code"] = (
                        "model_not_found"
                        if decision.error_code == "upstream_request_invalid" and "model_not_found" in observed_codes
                        else next((code for code in observed_codes if code in UPSTREAM_MACHINE_ERROR_CODES), None)
                    )
                trace.terminal_error = {
                    **identity.payload(),
                    "reason": _terminal_reason(decision),
                    "stream_started": outcome.stream_started,
                    "http_status": (
                        outcome.http_status
                        if type(outcome.http_status) is int and 100 <= outcome.http_status <= 599
                        else None
                    ),
                    **detail,
                }
                trace.terminal_error_by = (request_id, trace.terminal_error)

    def record_attempt_quota_cut(
        self, turn_id: Optional[str], *, request_id: str, evidence: QuotaCutEvidence,
    ) -> None:
        """Name a surfaced attempt's quota cut before its terminal projection is produced.

        The caller can read the forwarded quota frame and report the failure
        while settlement still runs; that acknowledgement freezes the Turn and
        keeps the same terminal error, so the cut still applies to it. A
        replacing backend error, a Stop or a newer attempt does not.
        """

        if turn_id is None:
            return
        with self._lock:
            trace = self._traces.get(turn_id)
            if trace is None or trace.outcome_frozen == "user_cancellation" or not self._surfaced_by(trace, request_id):
                return
            trace.ending_quota_cut = evidence

    @staticmethod
    def _surfaced_by(trace: TurnTrace, request_id: str) -> bool:
        """Whether this request's surfaced attempt is still the Turn's current terminal error."""

        owner = trace.terminal_error_by
        return (
            trace.terminal_error is not None and owner is not None
            and owner[0] == request_id and owner[1] is trace.terminal_error
        )

    def withdraw_terminal_error(self, turn_id: Optional[str], *, request_id: str) -> None:
        """Drop the terminal a handed-back request surfaced; it did not end the turn."""

        if turn_id is None:
            return
        with self._lock:
            trace = self._traces.get(turn_id)
            if trace is None or trace.outcome_frozen or trace.terminal_error_by is None:
                return
            owner, value = trace.terminal_error_by
            if owner == request_id and trace.terminal_error is value:
                trace.terminal_error = None
                trace.terminal_error_by = None

    @staticmethod
    def _resolve_settlement_future(future: asyncio.Future[None]) -> None:
        if not future.done():
            future.set_result(None)

    def _wake_settlement_waiters(
        self,
        waiters: Iterable[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]],
    ) -> None:
        for loop, future in waiters:
            if future.done() or loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(self._resolve_settlement_future, future)
            except RuntimeError:
                pass

    @staticmethod
    def _stamp_trace_finishing(trace: TurnTrace) -> None:
        if not trace.finishing:
            trace.finishing = True
        if trace.finishing_deadline is None:
            trace.finishing_deadline = _monotonic() + PROVENANCE_SETTLEMENT_WAIT_SECONDS

    def mark_turn_finishing(self, turn_id: str) -> None:
        """Mark an active turn trace as entering terminalization before ``settle()``."""

        normalized = str(turn_id or "").strip()
        if not normalized:
            return
        with self._lock:
            trace = self._traces.get(normalized)
            if trace is not None:
                self._stamp_trace_finishing(trace)

    def wake_all_settlement_waiters(self) -> None:
        """Release all pending settlement waiters (used during gateway shutdown)."""

        with self._lock:
            waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []
            for pending in self._settlement_waiters.values():
                waiters.extend(pending)
            self._settlement_waiters.clear()
        if waiters:
            self._wake_settlement_waiters(waiters)

    async def wait_for_finishing_settlement(
        self,
        turn_id: str,
        *,
        timeout: float,
    ) -> bool:
        """Wait for an already-finishing turn trace to complete ``settle()``.

        Returns ``True`` when awakened by settlement, or ``False`` immediately
        if ``turn_id`` has no active finishing trace, its per-turn settlement
        deadline has already elapsed, or ``timeout`` expires first.
        """

        normalized = str(turn_id or "").strip()
        if not normalized or timeout <= 0:
            return False
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        entry = (loop, future)
        with self._lock:
            trace = self._traces.get(normalized)
            if trace is None or not trace.finishing:
                return False
            remaining = timeout
            if trace.finishing_deadline is not None:
                remaining = min(timeout, trace.finishing_deadline - _monotonic())
                if remaining <= 0:
                    return False
            self._settlement_waiters.setdefault(normalized, []).append(entry)
        try:
            await asyncio.wait_for(asyncio.shield(future), timeout=remaining)
            return True
        except (TimeoutError, asyncio.TimeoutError):
            return False
        finally:
            with self._lock:
                waiters = self._settlement_waiters.get(normalized)
                if waiters is not None:
                    try:
                        waiters.remove(entry)
                    except ValueError:
                        pass
                    if not waiters:
                        self._settlement_waiters.pop(normalized, None)

    def close_turn_admission(self, turn_id: str, *, settled_by: Optional[str]) -> None:
        """Latch the FSM boundary without discarding already-owned requests."""

        with self._lock:
            trace = self._traces.get(str(turn_id or "").strip())
            if trace is None:
                return
            self._stamp_trace_finishing(trace)
            if trace.admission_closed:
                return
            trace.admission_closed = True
            had_recovery = bool(trace.recovery_requests)
            trace.recovery_requests.clear()
            if settled_by in _USER_CANCELLATIONS:
                # Preserve the exact facts present at Stop. Teardown may expose
                # a later producer success, but cannot change who ended the turn.
                trace.outcome_frozen = "user_cancellation"
        if had_recovery:
            self._notify_recovery_changed(turn_id)

    def settle(self, turn_id: str, *, settled_by: Optional[str], ts: Optional[str] = None) -> None:
        normalized_turn_id = str(turn_id or "").strip()
        if not normalized_turn_id:
            return
        self.close_turn_admission(normalized_turn_id, settled_by=settled_by)
        waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []
        try:
            with self._lock:
                try:
                    trace = self._traces.pop(normalized_turn_id, None)
                    scope_keys = self._turn_scopes.pop(normalized_turn_id, set())
                    poisoned = False
                    for key in scope_keys:
                        scope = self._scopes.get(key)
                        if scope is None:
                            continue
                        poisoned = poisoned or scope.untracked_use
                        scope.active_turns.discard(normalized_turn_id)
                        scope.ambiguous_turns.discard(normalized_turn_id)
                        scope.prepared_routes.pop(normalized_turn_id, None)
                        scope.routing_conflicts.discard(normalized_turn_id)
                    if trace is None or trace.ambiguous or poisoned:
                        return

                    served = trace.served
                    terminal_error = trace.terminal_error
                    canceled_attempt = None
                    supply_state = None
                    terminal_history_committed = (
                        (
                            trace.terminal_outcome is not None
                            and trace.terminal_outcome.outcome != "canceled"
                        )
                        or trace.terminal_error is not None
                        or trace.served is not None
                    )
                    if settled_by in _USER_CANCELLATIONS and not terminal_history_committed:
                        outcome = "canceled"
                        canceled_attempt = (
                            trace.pending_attempt.payload()
                            if trace.pending_attempt is not None
                            else None
                        )
                        served = None
                        terminal_error = None
                    elif settled_by in _USER_CANCELLATIONS:
                        logger.info(
                            "Ignored stopped settlement after terminal Model Hub history was committed",
                            extra={"turn_id": normalized_turn_id},
                        )
                        if trace.model_supply_state is not None:
                            outcome = "no_candidate"
                            served = None
                            terminal_error = None
                            supply_state = trace.model_supply_state
                        elif terminal_error is not None:
                            outcome = "failed_terminal"
                            served = None
                        elif served is not None:
                            outcome = "served"
                        elif trace.failed_attempts:
                            outcome = "exhausted"
                        else:
                            return
                    elif trace.model_supply_state is not None:
                        outcome = "no_candidate"
                        served = None
                        terminal_error = None
                        supply_state = trace.model_supply_state
                    elif settled_by in {
                        SETTLED_BY_NO_TERMINAL_RESULT,
                        SETTLED_BY_BACKEND_REFRESH,
                    }:
                        interrupted_attempt = (
                            trace.pending_attempt.payload()
                            if trace.pending_attempt is not None
                            else served
                        )
                        if terminal_error is None and interrupted_attempt is None:
                            if not trace.failed_attempts:
                                return
                            outcome = "exhausted"
                        else:
                            outcome = "failed_terminal"
                            served = None
                            terminal_error = terminal_error or {
                                **interrupted_attempt,
                                "reason": "stream_interrupted",
                                "stream_started": True,
                            }
                    elif (
                        settled_by == SETTLED_BY_TERMINAL_RESULT
                        and trace.pending_attempt is not None
                        and trace.pending_attempt.channel == "native_cli"
                    ):
                        outcome = "served"
                        served = trace.pending_attempt.payload()
                        terminal_error = None
                    elif terminal_error is not None:
                        outcome = "failed_terminal"
                        served = None
                    elif served is not None:
                        outcome = "served"
                    elif trace.failed_attempts:
                        outcome = "exhausted"
                    else:
                        return

                    self.store.put(
                        {
                            "contract_version": 23,
                            "turn_id": normalized_turn_id,
                            "ts": ts or _utc_now_iso(),
                            "agent": trace.agent,
                            "requested_model_id": trace.requested_model_id,
                            "outcome": outcome,
                            "failed_attempts": list(trace.failed_attempts),
                            "served": served,
                            "terminal_error": terminal_error,
                            "canceled_attempt": canceled_attempt,
                            "model_supply_state": supply_state,
                            "blockers": (
                                list(trace.blockers)
                                if outcome == "no_candidate"
                                else []
                            ),
                        }
                    )
                finally:
                    waiters = self._settlement_waiters.pop(normalized_turn_id, [])
        finally:
            if waiters:
                self._wake_settlement_waiters(waiters)
