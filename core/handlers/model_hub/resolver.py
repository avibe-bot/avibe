"""Pure Model Hub routing from explicit overrides and backend defaults."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Collection, Literal, Mapping
from urllib.parse import urlsplit

from config.v2_config import (
    MODEL_HUB_BACKENDS,
    ModelHubConfig,
    ModelHubRouteConfig,
    ModelHubRouteHopConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
    normalized_model_hub_override,
)


from modules.agents.catalog import AgentBackend
from .relay_families import RelayFamily, relay_families

BackendName = AgentBackend
ResolutionChannel = Literal["direct", "native_cli", "hub", "unavailable"]
SupplyStatus = Literal["ok", "degraded", "waiting", "interrupted"]
RouteOrigin = Literal["automatic", "manual", "passthrough"]
CacheTtl = Literal["5m", "30m", "1h", "12h"]
_CACHE_TTL_VALUES = frozenset(("5m", "30m", "1h", "12h"))
_GPT_MODEL = re.compile(
    r"gpt-(?P<major>\d+)(?:\.(?P<minor>\d+))?(?:-[a-z0-9]+(?:[.-][a-z0-9]+)*)?",
    re.ASCII,
)


@dataclass(frozen=True)
class EffectiveModelRoute:
    manual_override: ModelHubRouteConfig | None
    route_origin: RouteOrigin | None
    hops: tuple[ModelHubRouteHopConfig, ...]
    cache_ttl: CacheTtl | None = None
    # Position matters: a selector and a fixed hop may resolve to the same wire ID.
    relay_selectors: tuple[RelayFamily | None, ...] = ()


@dataclass(frozen=True)
class SourceRecoveryAnnotation:
    reason: str
    retry_at: str | None = None
    in_flight: bool = False
    # Recovery retires only this exact old disk observation, never a later
    # cooldown in a fresh config or a draft with the same Source identity.
    retired_cooldown: tuple[str | None, str | None] | None = None


def unreadable_source_view(source: ModelHubSourceConfig) -> ModelHubSourceConfig:
    """The Source as shown and routed while the engine runs without its credential; never saved."""
    detail_key = "models.source.needs_action.credential_unreadable"
    return replace(source, state=ModelHubSourceStateConfig(status="needs_action", detail_key=detail_key))


@dataclass(frozen=True)
class ExactHopInspection:
    """Canonical identity and live eligibility for one effective Route hop."""

    backend: BackendName
    menu_model: str
    source_id: str | None
    model_id: str | None
    source: ModelHubSourceConfig | None
    configuration_eligible: bool
    inventory_member: bool
    supply_eligible: bool
    runnable: bool
    structural_blocker: bool
    reason: str | None
    retry_at: str | None
    backoff: bool = False
    recovery: Literal["eligible", "in_flight"] | None = None
    cooldown: bool = False
    cooldown_reason: str | None = None
    relay_selector: RelayFamily | None = None

    def excluded_by(self, sources: Collection[str], hops: Collection[tuple[str, str]]) -> bool:
        """A Source refusal covers the Source; a local incompatibility covers only its exact model."""
        return self.source_id in sources or (self.source_id, self.model_id) in hops

    @property
    def temporary_blocker(self) -> bool:
        return (
            self.source is not None and self.supply_eligible
            and not self.structural_blocker
            and self.model_id is not None
            and self.source.state_for(self.model_id).status not in {"needs_action", "error"}
            and (self.backoff or self.cooldown or self.recovery == "in_flight")
        )

    @property
    def identity(self) -> tuple[BackendName, str, str | None, str | None]:
        return self.backend, self.menu_model, self.source_id, self.model_id


@dataclass(frozen=True)
class ModelHubTurnResolution:
    backend: BackendName
    channel: ResolutionChannel
    requested_model: str
    target_model: str
    source: ModelHubSourceConfig | None
    manual_override: ModelHubRouteConfig | None = None
    route_origin: RouteOrigin | None = None
    cache_ttl: CacheTtl | None = None
    cache_ttl_wire: bool = False
    developer_instructions_wire: bool = False
    matching_sources: tuple[ModelHubSourceConfig, ...] = ()
    candidates: tuple[ModelHubSourceConfig, ...] = ()
    candidate_hops: tuple[ExactHopInspection, ...] = ()
    projectable_hops: tuple[ExactHopInspection, ...] = ()
    source_model_ids: tuple[tuple[str, str], ...] = ()
    inspected_hops: tuple[ExactHopInspection, ...] = ()
    unsupported_source_ids: tuple[str, ...] = ()
    route_unconfigured: bool = False
    route_reason: str | None = None
    provider: str | None = None
    recoverable_source_ids: tuple[str, ...] = ()
    supply_status: SupplyStatus | None = None

    def self_healing_hops(self, supply_channel: str | None) -> tuple[ExactHopInspection, ...]:
        """Blocked hops that may become runnable unattended, for recovery control.

        ``supply_status`` answers whether the user owes an action, so one revoked
        key makes a chain ``interrupted``. Whether a request may wait is a
        different question: any of these hops lets it wait for recovery.
        """

        return tuple(
            hop for hop in self.inspected_hops
            if hop.temporary_blocker
            and (supply_channel is None or hop.source.supply_channel == supply_channel)
        )

    @property
    def needs_person(self) -> bool:
        """Every hop is a Hub Source in a saved state that only the person clears.

        Stricter than ``interrupted``: one hop that is ready, untried or cooling, or a program's own sign-in, and
        the route may serve again without anybody.
        """

        return bool(self.inspected_hops) and all(
            hop.source is not None and hop.source.supply_channel == "hub" and hop.model_id is not None
            and hop.source.state_for(hop.model_id).status in {"needs_action", "error"}
            for hop in self.inspected_hops
        )

    @property
    def structural_blocker_reason(self) -> str | None:
        if self.route_reason in {"route_unconfigured", "set_aside"}:
            return self.route_reason
        return next(
            (
                inspection.reason
                for inspection in self.inspected_hops
                if inspection.structural_blocker
            ),
            None,
        )


def allowed_origins(source: ModelHubSourceConfig) -> tuple[str, ...]:
    if source.kind == "api_key":
        return ()
    if source.supply_channel == "hub":
        return tuple(MODEL_HUB_BACKENDS)
    if source.vendor == "anthropic":
        return ("claude",)
    if source.vendor == "openai":
        return ("codex",)
    return ()


def source_eligible_for_backend(source: ModelHubSourceConfig, backend: str) -> bool:
    return ModelHubConfig.source_eligible_for_backend(source, backend)


def parse_model_hub_timestamp(value: str) -> datetime:
    """Compare ISO instants, interpreting older naive records as UTC."""

    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def source_retry_ready(source: ModelHubSourceConfig, now: datetime | None) -> bool:
    if source.state.status != "cooldown" or now is None:
        return False
    try:
        retry_at = parse_model_hub_timestamp(source.state.retry_at or "")
    except ValueError:
        return False
    return retry_at <= now


def source_after_cooldown_recovery(
    source: ModelHubSourceConfig,
    now: datetime | None,
) -> ModelHubSourceConfig:
    if not source_retry_ready(source, now):
        return source
    return replace(
        source,
        state=replace(
            source.state,
            status=("active" if source.supply_channel == "native_cli" else "standby"),
            retry_at=None,
            detail_key=None,
        ),
    )


def source_runnable(
    source: ModelHubSourceConfig,
    *,
    now: datetime | None,
    unavailable_source_ids: frozenset[str] = frozenset(),
    model_supported: bool = True,
) -> bool:
    if not model_supported:
        return False
    if source.id in unavailable_source_ids:
        return False
    if source.state.status in {"active", "standby"}:
        return True
    return source_retry_ready(source, now)


_CLAUDE_FAMILY_ALIASES = {
    "fable": "fable",
    "opus": "opus",
    "opus[1m]": "opus",
    "sonnet": "sonnet",
    "sonnet[1m]": "sonnet",
    "haiku": "haiku",
}
_CLAUDE_MODEL_ID = re.compile(
    r"^claude-(?P<family>opus|sonnet|haiku|fable)-(?P<version>\d+(?:-\d+)*?)(?:-(?P<date>\d{8}))?$"
)


def _parsed_claude_model_id(model_id: str) -> tuple[str, tuple[int, ...], int | None] | None:
    match = _CLAUDE_MODEL_ID.fullmatch(model_id)
    if match is None:
        return None
    return (
        match.group("family"),
        tuple(int(part) for part in match.group("version").split("-")),
        int(match.group("date")) if match.group("date") else None,
    )


def matching_v1_model_id(
    *,
    backend: BackendName,
    requested_model: str,
    source: ModelHubSourceConfig,
    include_manual: bool = False,
    reasoning_effort: str | None = None,
) -> str | None:
    """Match one inventory id using the established literal/native Claude policy.

    A Claude family alias is a selector the Claude CLI rewrites to a concrete id
    before any request, so no Source can be asked for it by name. It therefore
    selects the newest observed member of its family on every Source, and falls
    back to literal identity only where a Hub Source lists no such member.
    """

    relay = relay_families(source, backend).get(requested_model)
    if relay is not None:
        return relay.target(reasoning_effort)

    observed_models = tuple(
        model
        for model in source.models
        if (include_manual or model.provenance == "discovered") and not model.retired
    )

    native_claude = (
        backend == "claude"
        and source.vendor == "anthropic"
        and source.supply_channel == "native_cli"
    )
    family = _CLAUDE_FAMILY_ALIASES.get(requested_model) if backend == "claude" else None
    if native_claude or family is not None:
        requested_version: tuple[int, ...] | None = None
        parsed_request = _parsed_claude_model_id(requested_model)
        if family is None and parsed_request is not None:
            family, requested_version, requested_date = parsed_request
            if requested_date is not None:
                return next(
                    (model.id for model in observed_models if model.id == requested_model),
                    None,
                )
        if family is not None:
            matches: list[tuple[tuple[int, ...], int, str]] = []
            for model in observed_models:
                parsed = _parsed_claude_model_id(model.id)
                if parsed is None:
                    continue
                candidate_family, candidate_version, candidate_date = parsed
                if candidate_family != family:
                    continue
                if requested_version is not None and candidate_version != requested_version:
                    continue
                matches.append((candidate_version, candidate_date or 0, model.id))
            if matches or native_claude:
                return max(matches)[2] if matches else None

    return next(
        (model.id for model in observed_models if model.id == requested_model),
        None,
    )


def source_model_retired(source: ModelHubSourceConfig, model_id: str) -> bool:
    return any(model.id == model_id and model.retired for model in source.models)


def source_supports_passthrough(source: ModelHubSourceConfig) -> bool:
    return source.kind == "api_key" and source.supply_channel == "hub" and source.protocol != "search"


# OpenRouter reserves credit upfront for prompt + max_tokens on every in-flight
# request. Capping Vibey's per-request output budget avoids exhausting modest
# prepaid balances across a few concurrent Sessions while leaving ample room
# for reasoning and multi-tool turns.
OPENROUTER_MAX_OUTPUT_TOKENS = 16_384


def is_openrouter_source(source: ModelHubSourceConfig) -> bool:
    """Whether a Model Hub Source targets OpenRouter."""

    if source.vendor == "openrouter":
        return True
    if not source.base_url:
        return False
    try:
        host = (urlsplit(source.base_url).hostname or "").lower()
    except ValueError:
        return False
    return host in {"openrouter.ai", "www.openrouter.ai"}


def is_official_openai_responses_route(
    config: ModelHubConfig,
    backend: BackendName,
    route: ModelHubRouteConfig,
) -> bool:
    """Whether every hop is the official OpenAI Responses GPT-5.6+ route.

    A missing/custom endpoint is deliberately not treated as official: an
    OpenAI-compatible relay may speak the same wire protocol without honoring
    OpenAI's prompt-cache retention option.
    """

    if backend != "vibey" or not route.hops:
        return False
    sources = {source.id: source for source in config.sources}
    for hop in route.hops:
        source = sources.get(hop.source_id)
        match = _GPT_MODEL.fullmatch(hop.model_id)
        if (
            source is None
            or source.vendor != "openai"
            or source.protocol != "openai_responses"
            or source.base_url is not None
            or match is None
            or (int(match.group("major")), int(match.group("minor") or 0)) < (5, 6)
        ):
            return False
    return True


def uses_developer_instructions_wire(
    config: ModelHubConfig,
    backend: BackendName,
    route: ModelHubRouteConfig,
) -> bool:
    """Whether every hop is an official OpenAI API-key Responses GPT-6.2+ route.

    Starting with GPT-6.2, OpenAI's Responses API appends top-level
    ``instructions`` after ``input`` and bills them uncached; reusable system
    instructions must go in the leading ``developer`` message of ``input``.
    Subscription (ChatGPT Codex OAuth) and custom-relay hops stay on top-level
    ``instructions`` so fallback across heterogeneous hops never breaks.
    """

    if backend != "vibey" or not route.hops:
        return False
    sources = {source.id: source for source in config.sources}
    for hop in route.hops:
        source = sources.get(hop.source_id)
        match = _GPT_MODEL.fullmatch(hop.model_id)
        if (
            source is None
            or source.kind != "api_key"
            or source.supply_channel != "hub"
            or source.vendor != "openai"
            or source.protocol != "openai_responses"
            or source.base_url is not None
            or match is None
            or (int(match.group("major")), int(match.group("minor") or 0)) < (6, 2)
        ):
            return False
    return True


def validate_cache_ttl_override(
    config: ModelHubConfig,
    backend: BackendName,
    route: ModelHubRouteConfig,
) -> None:
    """Validate route-local cache lifetime without granting relay OpenAI semantics."""

    ttl = route.cache_ttl
    if ttl is None:
        return
    if backend != "vibey":
        raise ValueError("cache_ttl is supported only for Vibey routes")
    if not isinstance(ttl, str) or ttl not in _CACHE_TTL_VALUES or not route.hops:
        raise ValueError("cache_ttl is not supported for this route")
    official_openai = is_official_openai_responses_route(config, backend, route)
    if ttl == "12h" and not official_openai:
        raise ValueError("12h is supported only by an official OpenAI Responses GPT-5.6+ route")
    if official_openai and ttl not in {"30m", "12h"}:
        raise ValueError("official OpenAI Responses routes support only 30m or 12h")
    if (
        backend == "vibey"
        and all(
            (source := next((item for item in config.sources if item.id == hop.source_id), None)) is not None
            and source.vendor == "anthropic"
            and source.protocol == "anthropic"
            and source.base_url is None
            for hop in route.hops
        )
        and ttl != "1h"
    ):
        raise ValueError("official Anthropic Claude routes support only 1h")


def effective_model_route(
    config: ModelHubConfig,
    backend: BackendName,
    requested_model: str,
    *,
    reasoning_effort: str | None = None,
) -> EffectiveModelRoute:
    """Choose one route tier before live health or transport restriction."""

    agent = config.agents[backend]
    override = normalized_model_hub_override(agent.routes.get(requested_model))
    by_id = {source.id: source for source in config.sources}
    if override is not None:
        # Keep persisted intent for editing; only the execution plan names wire IDs.
        hops = []
        selectors = []
        for hop in override.hops:
            source = by_id.get(hop.source_id)
            family = relay_families(source, backend).get(hop.model_id) if source else None
            if family is None:
                hops.append(hop)
            elif (target := family.target(reasoning_effort)) is not None:
                hops.append(ModelHubRouteHopConfig(hop.source_id, target))
            else:
                continue
            selectors.append(family)
        return EffectiveModelRoute(override, "manual", tuple(hops), override.cache_ttl, tuple(selectors))
    if not requested_model or not any(model.id == requested_model for model in agent.models):
        return EffectiveModelRoute(None, None, ())
    sources = [
        by_id[source_id]
        for source_id in agent.sources.order
        if source_id in by_id and source_eligible_for_backend(by_id[source_id], backend)
    ]
    matches = tuple(
        ModelHubRouteHopConfig(source.id, matched)
        for source in sources
        if (matched := matching_v1_model_id(
            backend=backend,
            requested_model=requested_model,
            source=source,
            include_manual=True,
            reasoning_effort=reasoning_effort,
        )) is not None
    )
    # Inventory absence is not evidence of supply. Unlisted API-key targets
    # remain available only through an explicit manual override above.
    return EffectiveModelRoute(
        None, "automatic" if matches else None, matches,
        relay_selectors=tuple(relay_families(by_id[h.source_id], backend).get(requested_model) for h in matches),
    )


def inspect_exact_hop(
    config: ModelHubConfig,
    backend: BackendName,
    menu_model: str,
    hop: ModelHubRouteHopConfig | None,
    *,
    now: datetime | None = None,
    unavailable_source_ids: frozenset[str] = frozenset(),
    supply_channel: Literal["hub"] | None = None,
    live_recovery: Mapping[tuple[str, str | None], SourceRecoveryAnnotation] | None = None,
) -> ExactHopInspection:
    """Inspect one exact hop without matching, substituting, or reordering it."""

    if hop is None:
        return ExactHopInspection(
            backend=backend,
            menu_model=menu_model,
            source_id=None,
            model_id=None,
            source=None,
            configuration_eligible=False,
            inventory_member=False,
            supply_eligible=False,
            runnable=False,
            structural_blocker=True,
            reason="route_unconfigured",
            retry_at=None,
        )

    source = next((item for item in config.sources if item.id == hop.source_id), None)
    if source is None:
        return ExactHopInspection(
            backend=backend,
            menu_model=menu_model,
            source_id=hop.source_id,
            model_id=hop.model_id,
            source=None,
            configuration_eligible=False,
            inventory_member=False,
            supply_eligible=False,
            runnable=False,
            structural_blocker=True,
            reason="source_missing",
            retry_at=None,
        )

    if (source.id, None) in (live_recovery or {}):
        source = unreadable_source_view(source)
    configuration_eligible = source_eligible_for_backend(source, backend)
    inventory_member = any(
        model.id == hop.model_id and not model.retired
        for model in source.models
    )
    channel_eligible = supply_channel is None or source.supply_channel == supply_channel
    model_supported = inventory_member or (
        source_supports_passthrough(source) and not source_model_retired(source, hop.model_id)
    )
    supply_eligible = configuration_eligible and model_supported and channel_eligible
    state = source.state_for(hop.model_id)
    runnable = supply_eligible and source_runnable(
        source if state is source.state else replace(source, state=state),
        now=now,
        unavailable_source_ids=unavailable_source_ids,
        model_supported=model_supported,
    )
    reason: str | None = None
    structural_blocker = False
    if not model_supported or not configuration_eligible:
        reason = "model_unsupported"
        structural_blocker = True
    elif source.id in unavailable_source_ids:
        reason = "native_cli_unavailable"
        structural_blocker = True
    elif state.status in {"needs_action", "error"}:
        reason = state.detail_key
    annotation = (live_recovery or {}).get((source.id, hop.model_id)) if source.supply_channel == "hub" else None
    backoff = False
    recovery = None
    cooldown = state.status == "cooldown"
    cooldown_reason = None
    retry_at = state.retry_at if cooldown else None
    if annotation is not None and supply_eligible and state.status not in {"needs_action", "error"}:
        if not structural_blocker:
            retired = (
                cooldown and annotation.retired_cooldown is not None
                and annotation.retired_cooldown == (state.retry_at, state.detail_key)
            )
            if retired:
                cooldown = False
            if annotation.reason != "recovery" and (annotation.reason != "network" or not cooldown):
                cooldown_reason = annotation.reason
            if annotation.reason == "recovery":
                if retired:
                    runnable = True
                    retry_at = None
            elif annotation.retry_at is not None:
                runnable = False
                retry_at = annotation.retry_at
                backoff = annotation.reason == "network" and not cooldown
                cooldown = not backoff
                if backoff:
                    reason = "models.source.backoff.connection_failed"
            else:
                recovery = "in_flight" if annotation.in_flight else "eligible"
                runnable = not annotation.in_flight
                cooldown = False
                retry_at = None
    return ExactHopInspection(
        backend=backend,
        menu_model=menu_model,
        source_id=source.id,
        model_id=hop.model_id,
        source=source,
        configuration_eligible=configuration_eligible,
        inventory_member=inventory_member,
        supply_eligible=supply_eligible,
        runnable=runnable,
        structural_blocker=structural_blocker,
        reason=reason,
        retry_at=retry_at,
        backoff=backoff,
        recovery=recovery,
        cooldown=cooldown,
        cooldown_reason=cooldown_reason,
    )


def _supply_status(
    inspections: tuple[ExactHopInspection, ...],
    *,
    now: datetime | None,
    unavailable_source_ids: frozenset[str],
) -> SupplyStatus:
    if not inspections:
        return "interrupted"
    if any(inspection.runnable for inspection in inspections):
        return "ok" if all(inspection.runnable for inspection in inspections) else "degraded"
    if all(
        inspection.temporary_blocker
        for inspection in inspections
    ):
        return "waiting"
    return "interrupted"


def resolve_model_hub_turn(
    config: ModelHubConfig,
    backend: BackendName,
    requested_model: str,
    *,
    now: datetime | None = None,
    unavailable_source_ids: frozenset[str] = frozenset(),
    supply_channel: Literal["hub"] | None = None,
    reasoning_effort: str | None = None,
    excluded_runnable_sources: frozenset[str] = frozenset(),
    excluded_runnable_hops: frozenset[tuple[str, str]] = frozenset(),
    live_recovery: Mapping[tuple[str, str | None], SourceRecoveryAnnotation] | None = None,
) -> ModelHubTurnResolution:
    """Annotate the effective route without changing its membership or tier."""

    requested_model = str(requested_model or "").strip()
    agent = config.agents.get(backend)
    if agent is None or agent.mode == "direct":
        return ModelHubTurnResolution(
            backend=backend,
            channel="direct",
            requested_model=requested_model,
            target_model=requested_model,
            source=None,
        )

    if backend == "opencode":
        if not requested_model:
            return ModelHubTurnResolution(
                backend=backend,
                channel="unavailable",
                requested_model=requested_model,
                target_model=requested_model,
                source=None,
                supply_status="interrupted",
            )

    route = effective_model_route(config, backend, requested_model, reasoning_effort=reasoning_effort)

    inspected_hops = tuple(
        inspect_exact_hop(
            config,
            backend,
            requested_model,
            hop,
            now=now,
            unavailable_source_ids=unavailable_source_ids,
            supply_channel=supply_channel,
            live_recovery=live_recovery,
        )
        for hop in route.hops
    )
    inspected_hops = tuple(
        replace(inspection, relay_selector=family) if family else inspection
        for inspection, family in zip(inspected_hops, route.relay_selectors, strict=True)
    )
    # Exclude only otherwise runnable hops ruled out for this request. A real
    # blocker is still material, even on a hop previously refused or skipped.
    if excluded_runnable_sources or excluded_runnable_hops:
        inspected_hops = tuple(
            hop for hop in inspected_hops
            if not (hop.runnable and hop.excluded_by(excluded_runnable_sources, excluded_runnable_hops))
        )
    route_reason = (
        inspect_exact_hop(
            config,
            backend,
            requested_model,
            None,
            now=now,
            unavailable_source_ids=unavailable_source_ids,
            supply_channel=supply_channel,
            live_recovery=live_recovery,
        ).reason
        if not route.hops
        else None
    )
    if not route.hops and (
        (route.manual_override is not None and not route.manual_override.hops and route.manual_override.set_aside_ids)
        or (route.manual_override is None and not agent.sources.order and config.set_aside_orders.get(backend))
    ):
        route_reason = "set_aside"
    matching_inspections = tuple(
        inspection
        for inspection in inspected_hops
        if inspection.source is not None
    )
    matching_sources = tuple(
        inspection.source
        for inspection in matching_inspections
        if inspection.source is not None
    )
    source_model_ids = tuple(
        (inspection.source_id, inspection.model_id)
        for inspection in matching_inspections
        if inspection.source_id is not None and inspection.model_id is not None
    )
    unsupported_source_ids = frozenset(
        inspection.source_id
        for inspection in matching_inspections
        if inspection.reason == "model_unsupported"
        and inspection.source_id is not None
    )
    runnable_inspections = tuple(
        inspection
        for inspection in matching_inspections
        if inspection.runnable
    )
    candidates = tuple(
        inspection.source
        for inspection in runnable_inspections
        if inspection.source is not None
    )
    projectable_hops = tuple(
        inspection
        for inspection in matching_inspections
        if inspection.configuration_eligible
        and (
            supply_channel is None
            or (
                inspection.source is not None
                and inspection.source.supply_channel == supply_channel
            )
        )
    )
    recoverable = tuple(
        hop.source.id
        for hop in matching_inspections
        if hop.source is not None and hop.model_id is not None
        and source_retry_ready(replace(hop.source, state=hop.source.state_for(hop.model_id)), now)
    )
    first_inspection = runnable_inspections[0] if runnable_inspections else None
    target_model = (
        first_inspection.model_id
        if first_inspection is not None
        else inspected_hops[0].model_id
        if inspected_hops
        else requested_model
    )
    channel: ResolutionChannel = "unavailable"
    first = first_inspection.source if first_inspection is not None else None
    if first is not None:
        channel = first.supply_channel
    cache_ttl = route.cache_ttl
    if route.manual_override is not None:
        try:
            validate_cache_ttl_override(config, backend, route.manual_override)
        except ValueError:
            cache_ttl = None
    return ModelHubTurnResolution(
        backend=backend,
        channel=channel,
        requested_model=requested_model,
        target_model=target_model or requested_model,
        source=first,
        manual_override=route.manual_override,
        route_origin=route.route_origin,
        cache_ttl=cache_ttl,
        cache_ttl_wire=(
            cache_ttl in {"30m", "12h"}
            and is_official_openai_responses_route(config, backend, route)
        ),
        developer_instructions_wire=uses_developer_instructions_wire(config, backend, route),
        matching_sources=matching_sources,
        candidates=candidates,
        candidate_hops=runnable_inspections,
        projectable_hops=projectable_hops,
        source_model_ids=source_model_ids,
        inspected_hops=inspected_hops,
        unsupported_source_ids=tuple(unsupported_source_ids),
        route_unconfigured=route_reason == "route_unconfigured",
        route_reason=route_reason,
        recoverable_source_ids=recoverable,
        supply_status=_supply_status(
            tuple(
                hop for hop in inspected_hops
                if supply_channel is None or hop.source is None
                or hop.source.supply_channel == supply_channel
                or hop.structural_blocker
                or (hop.model_id is not None and hop.source.state_for(hop.model_id).status in {"needs_action", "error"})
            ),
            now=now,
            unavailable_source_ids=unavailable_source_ids,
        ),
    )
