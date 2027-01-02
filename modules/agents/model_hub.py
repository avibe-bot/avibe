"""Per-turn Model Hub selection and backend runtime injection."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import copy
import re
import shutil
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Mapping, Optional, cast
from urllib.parse import urlsplit

from config import paths
from config.atomic_io import write_atomic
from config.v2_config import MODEL_HUB_BACKENDS, ModelHubConfig, ModelHubSourceConfig, ModelHubSourceStateConfig
from core.agent_session_context import session_speed_for_context
from core.handlers.model_hub.member_declarations import listed_context, route_metadata
from core.handlers.model_hub.capability_evidence import identity_digest
from core.handlers.model_hub.native_refusal import NativeRefusal, PendingFirstBind
from core.handlers.model_hub.fast_mode import normalized_speed
from core.ordered_worker import OrderedWorker
from core.handlers.model_hub.classification import ResolutionDecision
from core.handlers.model_hub.events import (
    EventAgent,
    EventReason,
)
from core.handlers.model_hub.hosted_turn import TurnHostedTools
from core.handlers.model_hub.identifiers import (
    OPENCODE_PROVIDER_BY_NATIVE_PROTOCOL,
    opencode_menu_model_id,
)
from core.handlers.model_hub.provenance import (
    ENGINE_DOWN_TURN_OUTCOME,
    HopOrigin,
    PreparedGatewayRoute,
    TurnOutcomeProjectionInput,
    exact_hop_blockers,
    is_unlisted_model_outcome,
    outcome_holds_input,
    project_turn_outcome_copy,
    render_turn_outcome_copy,
    supply_interruption_reason,
)
from core.handlers.model_hub.resolver import (
    OPENROUTER_MAX_OUTPUT_TOKENS,
    BackendName,
    CacheTtl,
    ExactHopInspection,
    ModelHubTurnResolution,
    is_openrouter_source,
    parse_model_hub_timestamp,
    resolve_model_hub_turn,
)
from core.handlers.model_hub.source_filter import SourceFilterHooks
from core.handlers.model_hub.source_filter_rewrite import RewriteRunner
from core.handlers.model_hub.service import (
    PRE_ATTEMPT_SETTLEMENT_GENERATION,
    ModelHubError,
    ModelHubService,
    create_default_service,
    project_opencode_public_model,
    turn_refusal,
)
from core.services.settings import load_config_or_default
from core.handlers.model_hub.turn_gateway import VIBEY_TURN_HEADER, ModelHubTurnGateway
from core.native_dispatch_phase import mark_prewrite_input_retired, mark_prewrite_recovery_required
from storage.rooms import TOPIC_INPUT
from modules.agents.catalog import display_name_for_backend
from vibe.codex_config import format_toml_basic_string
from vibe.i18n import t
from vibe.model_hub_runtime.api_key_vendors import responses_reasoning_shape


logger = logging.getLogger(__name__)

LaunchChannel = Literal["direct", "native_cli", "hub"]
TurnMode = Literal["direct", "hub"]
# Stamps each settled turn's mode on its Message rows, one at a time, in settlement
# order. Settlement never waits on this database write; an abandoned stamp costs
# only that turn's provenance detail, and SQLite rolls back a write cut off
# mid-transaction.
_TURN_MODE_WRITER = OrderedWorker("model-hub-turn-mode")


def _replayed_reasoning(source: ModelHubSourceConfig, *, to_relays: bool) -> Literal["part", "parts"] | None:
    """How a Responses key gets its own clear thoughts back: as its vendor declares, a relay as a list.

    A relay passes on what the model behind it said. DeepSeek and GLM return their thoughts
    as ``reasoning_text`` and can refuse the next step of a tool loop without them. Nothing is
    sent to a relay that returned none, and never another Source's or model's thoughts.
    An engine older than this Avibe's own refuses the list: ``to_relays`` is false while one serves.
    """
    declared = responses_reasoning_shape(source.vendor, source.base_url)
    if declared:
        return declared
    relay = to_relays and HopOrigin.classify_source(source.kind, source.vendor, source.base_url) == "relay_key"
    return "parts" if relay else None


def _log_turn_mode_failure(stamp: Future[None]) -> None:
    if stamp.cancelled():
        return
    error = stamp.exception()
    if error is not None:
        logger.warning("Model Hub turn mode was not stored", exc_info=error)


def drain_turn_mode_stamps(timeout: float) -> bool:
    """Wait up to ``timeout`` for every queued mode stamp; abandon the rest and return False on timeout."""

    return _TURN_MODE_WRITER.drain(timeout)


_CONTEXT_LAUNCH_ATTR = "_vibe_model_hub_launch"
_CONTEXT_MODE_ATTR = "_vibe_model_hub_turn_mode"
_CONTEXT_FAILURE_RECORDED_ATTR = "_vibe_model_hub_failure_recorded"
#: ``resolve_model_hub_launch(speed=...)``: the tier is the one dispatch copied onto the context.
_CONTEXT_SPEED: Any = object()
# Older native clients sometimes expose only a terminal sentence. These are
# entire diagnostics, never substrings of an exception or a quoted tool log.
_NATIVE_TERMINALS = {
    "quota exhausted": "quota_exhausted",
    "usage quota exceeded": "quota_exhausted",
    "The usage limit has been reached": "quota_exhausted",
    "429 rate limit": "rate_limited",
    "503 server error": "server_error",
}
_NATIVE_DELAYS = {"quota_exhausted": 300, "rate_limited": 60, "server_error": 30, "network": 30}
_OWN_SIGN_IN_ROUNDS = 3
_OWN_SIGN_IN_RECHECK_SECONDS = 5.0

# Legacy gateway-less Hub launches only. Never search native diagnostics.
_NATIVE_QUOTA_RE = re.compile(
    r"(?:quota|usage|credit|billing).{0,32}(?:exhaust|exceed|limit|deplet|insufficient)|"
    r"(?:exhaust|exceed|limit|deplet|insufficient).{0,32}(?:quota|usage|credit|billing)|"
    r"(?:hit|reached).{0,24}(?:usage )?limit|limit.{0,24}reset",
    re.IGNORECASE,
)
_NATIVE_RATE_RE = re.compile(r"(?:\b429\b|rate[_ -]?limit|too many requests)", re.IGNORECASE)
_SERVER_ERROR_RE = re.compile(r"(?:\b5\d\d\b|server[_ -]?error|internal server error)", re.IGNORECASE)
_NETWORK_ERROR_RE = re.compile(
    r"(?:timed?\s*out|timeout|connection (?:failed|reset|refused)|network (?:error|unreachable))",
    re.IGNORECASE,
)
#: Vibey's own instructions and tools take some 10,000 tokens. A listed length smaller than this leaves no room for a
#: message and an answer: if it is wrong it would stop a model that works, and if it is right nothing fits anyway.
_LISTED_CONTEXT_MIN = 16_000


@dataclass(frozen=True)
class ModelHubLaunch:
    backend: BackendName
    channel: LaunchChannel
    requested_model: str
    target_model: str
    runtime_model: str
    source_id: Optional[str] = None
    gateway_base_url: Optional[str] = None
    gateway_token: Optional[str] = field(default=None, repr=False)
    gateway_request_metadata: dict[str, str] = field(default_factory=dict, repr=False)
    context_window: Optional[int] = None
    max_output_tokens: Optional[int] = None
    supports_tools: Optional[bool] = None
    supports_reasoning: Optional[bool] = None
    reasoning_efforts: tuple[str, ...] = ()
    settlement_generation: Optional[int] = field(default=None, repr=False)
    protocol: Optional[str] = None
    provider: Optional[str] = None
    input_limit: Optional[int] = None
    supports_images: Optional[bool] = None
    # Vibey only: the route-local prompt-cache lifetime override. Canonical
    # response rows and served-hop metadata carry Source identity, but the C-9
    # clock intentionally remains keyed by provider/model rather than Source.
    cache_ttl: CacheTtl | None = None
    cache_ttl_wire: bool = False
    developer_instructions_wire: bool = False
    responses_reasoning: Literal["part", "parts"] | None = None
    # Vibey only: each enabled hosted tool's mode, declaration, executor and replay.
    hosted_tools: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    # Hub launches: the Source's credential-free identity, from the snapshot its origin came from.
    source_identity: Optional[str] = None
    # Vibey only: where the target model's list price steps up with its context, ascending (C-6, C-9 section 1).
    context_price_steps: tuple[int, ...] = ()
    pending_first_bind: PendingFirstBind | None = field(default=None, repr=False, compare=False)
    native_responses_refusal: NativeRefusal | None = field(default=None, compare=False)
    native_responses_grant: str | None = field(default=None, repr=False, compare=False)
    native_retry_state: ModelHubSourceStateConfig | None = field(default=None, repr=False, compare=False)
    google_subscription: bool = False

    def to_hop_resolution(self) -> dict[str, Any]:
        """Project C-6 from the same launch that owns routing and credentials."""

        if (
            self.backend != "vibey" or self.channel != "hub"
            or not self.protocol or not self.provider or not self.source_id or not self.source_identity
            or not self.gateway_base_url or not self.gateway_token
        ):
            raise ModelHubError("mapping_target_unavailable", status=409)
        return {
            "backend": self.backend,
            "requested_model": self.requested_model,
            "protocol": self.protocol,
            "base_url": f"{self.gateway_base_url.rstrip('/')}/{'v1beta' if self.protocol == 'google' else 'v1'}",
            "token": self.gateway_token,
            "runtime_model": self.runtime_model,
            "source_id": self.source_id,
            "source_identity": self.source_identity,
            "cache_ttl": self.cache_ttl,
            "cache_ttl_wire": self.cache_ttl_wire,
            "developer_instructions_wire": self.developer_instructions_wire,
            **({"responses_reasoning": self.responses_reasoning} if self.responses_reasoning else {}),
            "provider": self.provider,
            **({"google_subscription": True} if self.google_subscription else {}),
            "request_headers": dict(self.gateway_request_metadata),
            **({"native_responses_grant": self.native_responses_grant} if self.native_responses_grant else {}),
            "capabilities": {
                "context_window": self.context_window,
                "input_limit": self.input_limit,
                "max_output_tokens": self.max_output_tokens,
                "supports_tools": self.supports_tools,
                "supports_images": self.supports_images,
                "supports_reasoning": self.supports_reasoning,
                "reasoning_efforts": list(self.reasoning_efforts),
                "context_price_steps": list(self.context_price_steps),
            },
            "hosted_tools": copy.deepcopy({tool: dict(entry) for tool, entry in self.hosted_tools.items()}),
        }

    @property
    def fingerprint(self) -> str:
        if self.channel == "direct":
            return "direct"
        if self.channel == "native_cli":
            identity = f"native_cli:{self.source_id or ''}"
        else:
            token_hash = hashlib.sha256((self.gateway_token or "").encode()).hexdigest()
            identity = ":".join(
                (
                    self.channel,
                    self.gateway_base_url or "",
                    token_hash,
                )
            )
        if self.backend != "claude":
            return identity
        process_settings = json.dumps(
            {
                "context_window": self.context_window,
                "max_output_tokens": self.max_output_tokens,
                "reasoning_efforts": self.reasoning_efforts,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        settings_hash = hashlib.sha256(process_settings.encode()).hexdigest()
        return f"{identity}:settings:{settings_hash}"


@dataclass(frozen=True)
class OpenCodeOverlay:
    path: Path
    content_hash: str
    content: bytes
    provider_ids: tuple[str, ...]
    model_provider_ids: tuple[tuple[str, str], ...]
    checked_identifiers: tuple[str, ...]
    available_identifiers: tuple[str, ...]
    launches: tuple[ModelHubLaunch, ...] = field(repr=False)


def bind_launch(context: Any, launch: ModelHubLaunch) -> None:
    try:
        setattr(context, _CONTEXT_LAUNCH_ATTR, launch)
        setattr(
            context,
            _CONTEXT_MODE_ATTR,
            "direct" if launch.channel == "direct" else "hub",
        )
        setattr(context, _CONTEXT_FAILURE_RECORDED_ATTR, False)
    except (AttributeError, TypeError):
        return


def bind_turn_mode(context: Any, mode: TurnMode) -> None:
    try:
        setattr(context, _CONTEXT_MODE_ATTR, mode)
    except (AttributeError, TypeError):
        return


def turn_mode_for_context(context: Any) -> TurnMode | None:
    value = getattr(context, _CONTEXT_MODE_ATTR, None)
    return value if value in {"direct", "hub"} else None


def launch_for_context(context: Any) -> ModelHubLaunch | None:
    value = getattr(context, _CONTEXT_LAUNCH_ATTR, None)
    return value if isinstance(value, ModelHubLaunch) else None


def persisted_launch_identity(launch: ModelHubLaunch | None) -> dict[str, str] | None:
    """Return the non-secret source identity needed to restore failure routing."""

    if launch is None or launch.channel == "direct" or not launch.source_id:
        return None
    # The attempt's settlement generation is deliberately not persisted: it
    # indexes the minting runtime's in-memory ledger and means nothing to the
    # runtime that restores this identity. ``bind_persisted_launch`` supplies the
    # only generation that is true across runtimes.
    return {
        "backend": launch.backend,
        "channel": launch.channel,
        "source_id": launch.source_id,
        "target_model": launch.target_model,
        # Where the attempt asks for its model: ``gateway_left_behind`` compares it after a restart.
        **({"gateway": launch.gateway_base_url} if launch.channel == "hub" and launch.gateway_base_url else {}),
    }


def gateway_left_behind(controller: Any, launch: ModelHubLaunch | None) -> bool:
    """Whether a taken-over attempt asks for its model at the gateway of an Avibe that is gone.

    Each start takes a new port and new tokens, so nothing at the old address answers it again. An attempt whose record
    names no address, and a runtime without a gateway of its own, prove nothing.
    """

    gateway = getattr(getattr(controller, "model_hub_runtime", None), "turn_gateway", None)
    if gateway is None or launch is None or launch.channel != "hub" or not launch.gateway_base_url:
        return False
    return gateway.base_url is None or launch.gateway_base_url != f"{gateway.base_url}/{launch.backend}"


def bind_persisted_launch(context: Any, payload: object) -> ModelHubLaunch | None:
    if not isinstance(payload, Mapping):
        return None
    backend = payload.get("backend")
    channel = payload.get("channel")
    source_id = payload.get("source_id")
    target_model = payload.get("target_model")
    if (
        backend not in MODEL_HUB_BACKENDS
        or channel not in {"native_cli", "hub"}
        or (backend == "vibey" and channel != "hub")
        or not isinstance(source_id, str)
        or not source_id
        or not isinstance(target_model, str)
        or not target_model
    ):
        return None
    launch = ModelHubLaunch(
        backend=cast(BackendName, backend),
        channel=cast(LaunchChannel, channel),
        requested_model=target_model,
        target_model=target_model,
        runtime_model=target_model,
        source_id=source_id,
        gateway_base_url=gateway if channel == "hub" and isinstance(gateway := payload.get("gateway"), str) else None,
        # Restoring an identity means the attempt outlived the runtime that
        # started it, so every attempt this runtime starts is newer. The
        # pre-attempt generation states exactly that: a later attempt on this
        # Source rejects this settlement, and an untouched Source still accepts it.
        settlement_generation=PRE_ATTEMPT_SETTLEMENT_GENERATION,
    )
    bind_launch(context, launch)
    return launch


def claude_settings_for_launch(base_settings: str, launch: ModelHubLaunch | None) -> str:
    """Pin Hub connection settings above every native settings source.

    Launch settings outrank user, project, and local settings, so a Hub turn
    keeps the user's own Claude preferences while the Hub owns the connection.
    """

    if launch is None or launch.backend == "vibey" or launch.channel != "hub":
        return base_settings
    settings = json.loads(base_settings)
    connection_env = build_claude_hub_env({}, launch)
    # Catalog limits assist planning through the subprocess environment. They
    # must not become launch-settings overrides of native user/project/local choices.
    connection_env.pop("CLAUDE_CODE_MAX_CONTEXT_TOKENS", None)
    connection_env.pop("CLAUDE_CODE_MAX_OUTPUT_TOKENS", None)
    settings["env"] = {**settings.get("env", {}), **connection_env}
    settings["apiKeyHelper"] = ""
    return json.dumps(settings)


async def resolve_model_hub_launch(
    controller: Any,
    backend: BackendName,
    requested_model: str,
    *,
    process_scope: Optional[str] = None,
    context: Any = None,
    config: Any = None,
    turn_id: Optional[str] = None,
    speed: Any = _CONTEXT_SPEED,
    reasoning_effort: str | None = None,
    prefer_hub: bool = False,
) -> ModelHubLaunch:
    """``speed`` is the processing tier this resolution asks for (``"fast"``, or None for standard).

    Left out, it is the tier of the Session row dispatch copied onto ``context``.
    A backend that follows its Session during a turn passes the tier the
    Session names now.

    ``prefer_hub`` passes over the program's own sign-in while a Hub source on the route can serve.
    """

    if backend not in MODEL_HUB_BACKENDS:
        return ModelHubLaunch(
            backend=backend,
            channel="direct",
            requested_model=requested_model,
            target_model=requested_model,
            runtime_model=requested_model,
        )
    router = getattr(controller, "model_hub_runtime", None)
    resolver = getattr(router, "resolve", None)
    if callable(resolver):
        # The Session this turn runs in may ask for its vendors' fast tier.
        if speed is _CONTEXT_SPEED:
            speed = session_speed_for_context(context)
        if turn_id is None:
            # Only the Turn's own dispatch task is found this way; a caller resolving
            # from another task (Vibey's later model calls) names its Turn itself.
            manager = getattr(controller, "session_turns", None)
            turn_lookup = getattr(manager, "model_hub_turn_id_for_task", None)
            turn_id = turn_lookup() if callable(turn_lookup) else None
        snapshot = {"config": config} if config is not None else {}
        try:
            launch = await resolver(
                backend,
                requested_model,
                process_scope=process_scope,
                turn_id=turn_id,
                **snapshot,
                **({"reasoning_effort": reasoning_effort} if reasoning_effort else {}),
                **({"speed": speed} if speed is not None else {}),
                **({"in_topic": True} if said_in_a_topic(context) else {}),
                **({"prefer_hub": True} if prefer_hub else {}),
            )
            # Only live dispatch has the typed initiator and claimed Delivery. Generic hop resolution
            # (previews, catalogs, hooks) cannot mint a native grant from a Session/turn string.
            if (backend == "vibey" and context is not None and turn_id and process_scope
                    and isinstance(router, ModelHubRuntimeRouter) and router.turn_gateway is not None
                    and launch.protocol == "openai_responses"):
                decision = await router.turn_gateway.admit_native_launch(launch, context, process_scope, turn_id)
                if isinstance(decision, PendingFirstBind):
                    return replace(launch, pending_first_bind=decision)
                if isinstance(decision, NativeRefusal):
                    return replace(launch, native_responses_refusal=decision)
                if isinstance(decision, str):
                    return replace(launch, native_responses_grant=decision)
            return launch
        except ModelHubError as exc:
            failure = _localized_launch_error(
                controller,
                backend,
                requested_model,
                exc,
            )
            _hold_unrunnable_input(context, failure)
            raise failure from None
    if backend == "vibey":
        raise ModelHubError("engine_down", status=503, turn_outcome=ENGINE_DOWN_TURN_OUTCOME)
    return ModelHubLaunch(
        backend=backend,
        channel="direct",
        requested_model=requested_model,
        target_model=requested_model,
        runtime_model=requested_model,
    )


async def resolve_opencode_overlay_launch(
    controller: Any,
    requested_model: str,
    overlay: OpenCodeOverlay | None,
    *,
    context: Any = None,
    config: Any = None,
    turn_id: Optional[str] = None,
) -> ModelHubLaunch:
    router = getattr(controller, "model_hub_runtime", None)
    resolver = getattr(router, "resolve_opencode_overlay_launch", None)
    if turn_id is None:
        manager = getattr(controller, "session_turns", None)
        turn_lookup = getattr(manager, "model_hub_turn_id_for_task", None)
        turn_id = turn_lookup() if callable(turn_lookup) else None
    if overlay is not None and callable(resolver):
        kwargs: dict[str, Any] = {}
        if config is not None:
            kwargs["config"] = config
        if turn_id is not None and isinstance(router, ModelHubRuntimeRouter):
            kwargs["turn_id"] = turn_id
        try:
            return await resolver(overlay, requested_model, **kwargs)
        except ModelHubError as exc:
            failure = _localized_launch_error(
                controller,
                "opencode",
                requested_model,
                exc,
            )
            _hold_unrunnable_input(context, failure)
            raise failure from None
    return await resolve_model_hub_launch(
        controller, "opencode", requested_model, context=context, config=config, turn_id=turn_id,
    )


def launch_refusal_copy(controller: Any, error: BaseException) -> str | None:
    """The copy a turn shows when the Hub refused its launch, or ``None``.

    The refusal names its turn-outcome matrix row, so every backend shows that
    row's copy as it is, never an exception name, a raw key, or a startup
    label around it.
    """

    outcome = turn_refusal(error)
    if outcome is None:
        return None
    return render_turn_outcome_copy(outcome, _language(controller))


_HUB_SUPPLY_REFUSALS = {
    "hub_disabled": "errors.modelHubDisabled",
    "gateway_off": "errors.modelGatewayOff",
    "no_source": "errors.modelSourceRequired",
}
# The turn-outcome copy whose fix is in Models: it sends its reader there, or names a backend's
# model list, which Models keeps (a model the person removed from the list, even its last one).
_MODELS_ROUTE_REFUSALS = frozenset(
    {"modelHub.launch.interrupted", "modelHub.launch.route_unconfigured", "modelHub.launch.route_set_aside",
     "modelHub.launch.route_set_aside_many", "modelHub.launch.model_unlisted",
     "modelHub.launch.credential_unreadable", "modelHub.launch.engine_locked"}
)
MODELS_PAGE_PATH = "/settings/models"


class ModelSupplyRefusal(ValueError):
    """A turn refused because the Model Hub leaves its backend no model to run on.

    It carries its copy, and whether Models is where the fix is: everywhere but an
    instance whose operator switched the Model Hub off, which takes Models away too.
    """

    def __init__(self, copy: str, *, fixed_in_models: bool) -> None:
        super().__init__(copy)
        self.fixed_in_models = fixed_in_models


def refusal_subject_name(
    controller: Any,
    backend: str,
    language: str,
    *,
    agent_id: str | None = None,
    agent_name: str | None = None,
) -> str:
    """Who a refusal says has no model: the Session's Bot by the name the Workbench shows it
    (「歪比」 for the main Bot in Chinese, or the name the person gave it), else the backend."""

    store = getattr(controller, "vibe_agent_store", None)
    agent = None
    if store is not None and (agent_id or agent_name):
        try:
            agent = store.get_by_id(agent_id) if agent_id else store.get(str(agent_name))
        except Exception:  # noqa: BLE001 - the backend's name still says who refused
            logger.debug("Could not read the Agent a refusal names", exc_info=True)
    # Only an Agent on this backend is the one refusing: another Bot's name would misname it.
    if agent is not None and getattr(agent, "backend", None) == backend:
        from core.bots import bot_display_name

        name = bot_display_name(agent, language)
        if name:
            return name
    return display_name_for_backend(backend)


_ENDS_LATIN = re.compile(r"[A-Za-z0-9]$")


def spaced_before_cjk(name: str, language: str) -> str:
    """``name`` as it sits before Chinese text in a Chinese sentence: CJK runs straight on
    (「歪比还没有」), a Latin letter or digit takes a space (「Vibey 还没有」). The Chinese copy
    has no space of its own after the name, so this decides it."""

    if str(language or "").lower().startswith("zh") and _ENDS_LATIN.search(name):
        return f"{name} "
    return name


def hub_supply_refusal(
    controller: Any,
    backend: str,
    language: str,
    *,
    agent_id: str | None = None,
    agent_name: str | None = None,
) -> ModelSupplyRefusal | None:
    """The refusal a turn raises when ``hub_supply_block`` names why ``backend`` has no model, else ``None``.

    It names the Session's Bot when the Agent running it (``agent_id``, else ``agent_name``) is one.
    """

    from config.v2_config import hub_supply_block

    store = getattr(getattr(controller, "model_hub_service", None), "store", None)
    block = hub_supply_block(backend, store.load() if store is not None else None)
    if block is None or block == "set_aside":
        return None
    subject = refusal_subject_name(controller, backend, language, agent_id=agent_id, agent_name=agent_name)
    return ModelSupplyRefusal(
        t(_HUB_SUPPLY_REFUSALS[block], language, backend=spaced_before_cjk(subject, language)),
        fixed_in_models=block != "hub_disabled",
    )


def is_model_hub_refusal(error: BaseException | None) -> bool:
    """Whether ``error`` is a Model Hub refusal, which states its own cause."""

    return isinstance(error, ModelSupplyRefusal) or turn_refusal(error) is not None


# The structured next step a Workbench notice carries; the Workbench draws it from its own copy.
MODELS_NEXT_STEP = "models"
SUPPLY_REFUSAL_RETRY_REASON = "model_supply_refusal"
HUB_DISABLED_RETRY_REASON = "model_hub_disabled"


def refusal_fixed_in_models(
    *,
    cause: BaseException | None = None,
    outcome: TurnOutcomeProjectionInput | None = None,
) -> bool:
    """Whether a refused turn's fix is in Models.

    A supply refusal says so itself; a turn outcome does when its own copy already
    sends the reader there.
    """

    if isinstance(cause, ModelSupplyRefusal):
        return cause.fixed_in_models
    refused = outcome if outcome is not None else turn_refusal(cause)
    copy = project_turn_outcome_copy(refused) if refused is not None else None
    return copy is not None and copy.key in _MODELS_ROUTE_REFUSALS


def models_next_step_text(controller: Any) -> str:
    """The IM line that ends a refusal whose fix is in Models.

    No IM identity maps to a Workbench principal, so the line makes no claim about its
    requester: it says who can fix it, offering Avibe Cloud's public URL when there is one.
    The Workbench draws its own next step from ``MODELS_NEXT_STEP`` instead.
    """

    from core.avibe_cloud import workbench_url

    language = _language(controller)
    url = workbench_url(MODELS_PAGE_PATH, getattr(controller, "config", None))
    return t("errors.modelsNextStepImUrl", language, url=url) if url else t("errors.modelsNextStepIm", language)


def hold_refused_input(context: Any, *, fixed_in_models: bool = True) -> None:
    """Keep an input the Model Hub refused for want of a model for an explicit retry.

    A supply refusal fails the same way until someone changes Models, so it must not
    spend the automatic startup retries a transient failure gets. The reason says
    whether Models is the fix, so the queue can offer it: an operator who switched the
    Model Hub off took Models away too.
    """

    if context is not None:
        mark_prewrite_recovery_required(
            context, SUPPLY_REFUSAL_RETRY_REASON if fixed_in_models else HUB_DISABLED_RETRY_REASON,
            until_a_model=fixed_in_models,
        )


def _hold_unrunnable_input(context: Any, error: ModelHubError) -> None:
    """Keep an input only a Models change can run for an explicit retry.

    Its model is not in the backend's list, or has no Route: sending it again
    unchanged fails the same way, so it must not spend the automatic startup
    retries a transient failure gets. The hold's reason names the refusal, as
    ``model_hub_model_unlisted`` or ``model_hub_route_unconfigured``.
    """

    outcome = error.turn_outcome
    if context is not None and outcome_holds_input(outcome):
        mark_prewrite_recovery_required(context, f"model_hub_{outcome.discriminator}", until_a_model=True)
    elif error.supply_state == "interrupted" and said_in_a_topic(context):
        hold_refused_input(context)  # Held in a topic means given back there as not sent, after this one try.


async def wait_for_own_sign_in(
    controller: Any, backend: str, request: Any, *, on_wait: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Hold the Turn while nothing can serve it but a program's own sign-in that cools, for three rounds at most.

    A Hub source is waited for by the gateway, inside the model request; the program's own sign-in has none.
    As a running Turn it keeps its place, shows the wait, and ends with a Stop, like that one. ``on_wait`` runs once,
    when the wait begins.
    """

    router = getattr(controller, "model_hub_runtime", None)
    if backend not in MODEL_HUB_BACKENDS or backend == "vibey" or not isinstance(router, ModelHubRuntimeRouter):
        return  # Vibey has no sign-in of its own.
    if request.subagent_model is not None:
        model, effort = request.subagent_model, request.subagent_reasoning_effort
    else:
        model, effort = request.vibe_agent_model, request.vibe_agent_reasoning_effort
    if not str(model or "").strip():
        return
    from core.model_hub_progress import publish_recovery_changed

    context = request.context
    turn_id = str((getattr(context, "platform_specific", None) or {}).get("turn_token") or "")
    started, rounds = router.service.now(), []
    try:
        while (hop := await router.cooling_own_sign_in(cast(BackendName, backend), model.strip(), effort)) is not None:
            if hop.retry_at not in rounds:
                rounds.append(hop.retry_at)
                if len(rounds) > _OWN_SIGN_IN_ROUNDS:
                    # The launch says what is wrong, once, and the message goes back to be sent again.
                    if said_in_a_topic(context):
                        hold_refused_input(context)
                    else:
                        mark_prewrite_input_retired(context, "own_sign_in_cooling", unsent=True)
                    return
                if turn_id:
                    router.own_sign_in_waits[turn_id] = {
                        "request_id": "launch", "phase": "waiting", "started_at": started.isoformat(),
                        "attempt_count": len(rounds), "source_id": hop.source_id, "reason": hop.reason,
                        "next_eligible_at": hop.retry_at, "window_end": hop.retry_at,
                    }
                    publish_recovery_changed(controller, turn_id)
                if len(rounds) == 1 and on_wait is not None:
                    await on_wait()
            remaining = (parse_model_hub_timestamp(hop.retry_at) - router.service.now()).total_seconds()
            # Another source may come back, or be added, before the deadline.
            await asyncio.sleep(min(max(remaining, 0.05), _OWN_SIGN_IN_RECHECK_SECONDS))
    finally:
        if router.own_sign_in_waits.pop(turn_id, None) is not None:
            publish_recovery_changed(controller, turn_id)


async def wait_for_the_engine(
    controller: Any, backend: str, request: Any, *, on_wait: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Hold a Turn that would go through the Model Hub while its engine is not here yet or does not start, however long.

    The gateway waits inside the model request, where the program's own clock runs. Here it has not begun. Shown and
    stopped like the wait above, and over when its way changes: he may have signed the program in meanwhile.
    """

    router = getattr(controller, "model_hub_runtime", None)
    if backend not in MODEL_HUB_BACKENDS or backend == "vibey" or not isinstance(router, ModelHubRuntimeRouter):
        return  # Vibey has no clock for its gateway.
    subagent = request.subagent_model is not None
    model = str((request.subagent_model if subagent else request.vibe_agent_model) or "").strip()
    effort = request.subagent_reasoning_effort if subagent else request.vibe_agent_reasoning_effort
    from core.model_hub_progress import publish_recovery_changed

    turn_id = str((getattr(request.context, "platform_specific", None) or {}).get("turn_token") or "")

    def observe(wait: dict | None) -> None:
        if turn_id and wait is not None:
            router.own_sign_in_waits[turn_id] = {**wait, "request_id": "launch"}
            publish_recovery_changed(controller, turn_id)

    waiting: asyncio.Future[None] | None = None
    try:
        service = router.service
        if not model or (service.had_an_engine and not await service.has_no_engine()):  # Then it is one small file.
            return
        # The way first: until an engine has worked here, asking for it waits for whoever is starting it, and a Stop with it.
        # His own sign-in needs none.
        if not await router.goes_through_the_engine(cast(BackendName, backend), model, effort) or not await service.has_no_engine():
            return
        if on_wait is not None:
            await on_wait()
        waiting = asyncio.ensure_future(router.service.wait_for_an_engine(observe))
        while not (await asyncio.wait({waiting}, timeout=_OWN_SIGN_IN_RECHECK_SECONDS))[0]:
            if await router.goes_through_the_engine(cast(BackendName, backend), model, effort) is False:
                return
        await waiting
    except ModelHubError:
        return  # Switched off meanwhile, for one. The launch says what is wrong.
    finally:
        if waiting is not None:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        if router.own_sign_in_waits.pop(turn_id, None) is not None:
            publish_recovery_changed(controller, turn_id)


def said_in_a_topic(context: Any) -> bool:
    payload = getattr(context, "platform_specific", None) or {}
    return str(payload.get("delivery_id") or "").startswith(TOPIC_INPUT)


def _language(controller: Any) -> str:
    return str(
        getattr(getattr(controller, "config", None), "language", "en")
        or "en"
    )


def _localized_launch_error(
    controller: Any,
    backend: BackendName,
    requested_model: str,
    error: ModelHubError,
) -> ModelHubError:
    if error.turn_outcome is None:
        return error
    detail = render_turn_outcome_copy(error.turn_outcome, _language(controller))
    if detail is None:
        return error
    return ModelHubError(
        error.code,
        status=error.status,
        detail=detail,
        supply_state=error.supply_state,
        data=error.data,
        blockers=error.blockers,
        turn_outcome=error.turn_outcome,
    )


# The Hub resolves, waits out recovery, and fails over before a stream's first
# model output, so Claude's pre-output windows are pinned to the CLI's maximum.
# The gateway keeps a slow resolution's HTTP status until shortly before the
# CLI's default first-byte window; a shorter native choice would abort it first.
_CLAUDE_HUB_TIMEOUTS = {
    "API_TIMEOUT_MS": "1800000",
    "CLAUDE_STREAM_FIRST_BYTE_TIMEOUT_MS": "1800000",
}


def build_claude_hub_env(
    base_env: dict[str, str],
    launch: ModelHubLaunch,
) -> dict[str, str]:
    """Return Claude environment overrides for the resolved Hub launch."""

    if launch.backend == "vibey" or launch.channel == "direct":
        return dict(base_env)
    if launch.channel == "hub":
        if not launch.gateway_base_url or not launch.gateway_token:
            raise ModelHubError("engine_down", status=503, turn_outcome=ENGINE_DOWN_TURN_OUTCOME)
        # The SDK merges overrides over os.environ, so deletion would revive
        # inherited auth. The same tombstones also mask project/local settings.
        masked_keys = {
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_CUSTOM_HEADERS",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
            "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
            "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CODE_USE_FOUNDRY",
        }
        result = {
            key: "" if key.startswith("ANTHROPIC_") or key in masked_keys else value
            for key, value in base_env.items()
        }
        result.update(dict.fromkeys(masked_keys, ""))
        result["ANTHROPIC_BASE_URL"] = launch.gateway_base_url
        result["ANTHROPIC_AUTH_TOKEN"] = launch.gateway_token
        result["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] = "1"
        result["CLAUDE_CODE_MAX_RETRIES"] = "0"
        # The Hub owns retry and failover. A stream error must not make the CLI
        # replay the whole turn as a second, non-streaming request.
        result["CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK"] = "1"
        # The CLI drops ``thinking.display="updates"`` only after an HTTP 400
        # whose message names it. A slow Hub resolution commits a 200 stream
        # first, so a Source that rejects the value would fail the turn instead
        # of the CLI retrying without it. Thinking and effort are unaffected.
        result["CLAUDE_CODE_THINKING_DISPLAY_UPDATES"] = "0"
        result.update(_CLAUDE_HUB_TIMEOUTS)
    else:
        # A native_cli hop keeps the user's official CLI authentication.
        result = dict(base_env)
    if launch.context_window is not None:
        result.setdefault("CLAUDE_CODE_MAX_CONTEXT_TOKENS", str(launch.context_window))
    if launch.max_output_tokens is not None:
        result.setdefault("CLAUDE_CODE_MAX_OUTPUT_TOKENS", str(launch.max_output_tokens))
    return result


def _loopback_proxy_exemption(gateway_base_url: str) -> str | None:
    """The ``NO_PROXY`` entry naming a loopback gateway, or None for any other host."""

    host = (urlsplit(gateway_base_url).hostname or "").lower()
    if host == "localhost":
        return host
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    return str(address) if address.is_loopback else None


def _exempt_loopback_gateway_from_proxies(env: dict[str, str], gateway_base_url: str) -> None:
    """Let the CLI reach the gateway on this machine without a proxy.

    Codex sends loopback requests through ``HTTP(S)_PROXY`` and through the
    macOS system proxy, whose exception list it does not read, so a turn's
    gateway request can end at a proxy that cannot reach it (the reported 502).
    ``NO_PROXY`` is the exemption Codex honors. The gateway host joins each
    exemption list the child already has, or a new ``NO_PROXY``; every other
    entry and proxy setting stays as it was.
    """

    entry = _loopback_proxy_exemption(gateway_base_url)
    if entry is None:
        return
    # Readers disagree on which spelling wins, and a present but empty value
    # still wins for Codex, so each list the child has is extended on its own.
    names = [name for name in ("NO_PROXY", "no_proxy") if name in env] or ["NO_PROXY"]
    for name in names:
        entries = [item.strip() for item in env.get(name, "").split(",") if item.strip()]
        if "*" in entries or entry in (item.lower() for item in entries):
            continue
        env[name] = ",".join([*entries, entry])


def build_codex_hub_launch(
    base_args: list[str],
    base_env: dict[str, str],
    launch: ModelHubLaunch,
    *,
    model_catalog_path: Path | None = None,
) -> tuple[list[str], dict[str, str] | None]:
    """Return app-server global overrides and environment for a Hub turn."""

    if launch.backend == "vibey" or launch.channel != "hub" or not launch.gateway_base_url or not launch.gateway_token:
        return list(base_args), None
    if model_catalog_path is None:
        raise ValueError("Codex Model Hub launches require a provider-safe model catalog")
    env = dict(base_env)
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE", "CODEX_API_KEY"):
        env.pop(key, None)
    env["AVIBE_MODEL_HUB_TOKEN"] = launch.gateway_token
    _exempt_loopback_gateway_from_proxies(env, launch.gateway_base_url)
    provider = "avibe_model_hub"
    gateway_v1 = f"{launch.gateway_base_url.rstrip('/')}/v1"
    overrides = [
        "-c",
        f'model_provider="{provider}"',
        "-c",
        f'model_providers.{provider}.name="Avibe Model Hub"',
        "-c",
        f'model_providers.{provider}.base_url="{gateway_v1}"',
        "-c",
        f'model_providers.{provider}.env_key="AVIBE_MODEL_HUB_TOKEN"',
        "-c",
        f'model_providers.{provider}.wire_api="responses"',
        "-c",
        f"model_providers.{provider}.supports_websockets=false",
        "-c",
        f"model_providers.{provider}.requires_openai_auth=false",
        "-c",
        f"model_providers.{provider}.request_max_retries=0",
        "-c",
        "features.unbounded_connection_retries=false",
        "-c",
        f"model_catalog_json={format_toml_basic_string(str(model_catalog_path))}",
    ]
    return overrides + list(base_args), env


_OPENCODE_PROTOCOL_PROVIDERS = {
    "openai_responses": {
        "id": OPENCODE_PROVIDER_BY_NATIVE_PROTOCOL["openai_responses"],
        "name": "Avibe · OpenAI",
        "npm": "@ai-sdk/openai",
    },
    "anthropic": {
        "id": OPENCODE_PROVIDER_BY_NATIVE_PROTOCOL["anthropic"],
        "name": "Avibe · Anthropic",
        "npm": "@ai-sdk/anthropic",
    },
}


def _provider_base_url(gateway_base_url: str) -> str:
    return f"{gateway_base_url.rstrip('/')}/v1"


def overlay_identifier_bytes(content: bytes) -> bytes:
    """Canonical visible identifier projection used by MH-OVL-001."""

    payload = json.loads(content)
    identifiers = [
        f"{provider_id}/{model_id}"
        for provider_id, provider in sorted(payload.get("provider", {}).items())
        for model_id in sorted(provider.get("models", {}))
    ]
    return json.dumps(identifiers, ensure_ascii=True, separators=(",", ":")).encode()


class ModelHubRuntimeRouter:
    """Select a supply channel once per turn and build ephemeral injections."""

    def __init__(
        self,
        *,
        service: ModelHubService | None = None,
        turn_gateway: ModelHubTurnGateway | None = None,
        overlay_path: Path | None = None,
        native_cli_ready: Callable[[BackendName], bool] | None = None,
    ) -> None:
        if service is None:
            service = create_default_service()
        self.service = service
        self.turn_gateway = turn_gateway
        gateway_correlation = getattr(turn_gateway, "correlation", None)
        gateway_store = getattr(gateway_correlation, "store", None)
        if (
            gateway_correlation is not None
            and gateway_store is not None
            and getattr(service, "correlation", None) is None
            and getattr(service, "provenance", None) is gateway_store
        ):
            try:
                service.correlation = gateway_correlation
            except AttributeError:
                pass
        self.overlay_path = overlay_path or paths.get_runtime_dir() / "model-hub" / "opencode-overlay.json"
        self._uses_default_native_cli_ready = native_cli_ready is None
        # Turn id -> the wait it shows (``core.model_hub_progress``).
        self.own_sign_in_waits: dict[str, dict[str, Any]] = {}
        self.native_cli_ready = native_cli_ready or self._default_native_cli_ready
        self.service.native_source_ready = self._native_source_ready
        self._last_launch: dict[tuple[BackendName, str], ModelHubLaunch] = {}
        self._last_supply_state: dict[
            tuple[BackendName, str],
            tuple[str, Optional[EventReason]],
        ] = {}

    @staticmethod
    def _default_native_cli_ready(
        backend: BackendName,
        *,
        verified_oauth: bool = False,
    ) -> bool:
        if backend == "vibey":
            return False
        runtime_config = getattr(load_config_or_default().agents, backend)
        cli_path = str(getattr(runtime_config, "cli_path", "") or "").strip()
        if (
            not bool(getattr(runtime_config, "enabled", False))
            or not cli_path
            or shutil.which(os.path.expanduser(cli_path)) is None
        ):
            return False
        if backend == "claude":
            from vibe.claude_config import read_claude_settings_env

            conflicts = {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"}
            settings_env = read_claude_settings_env()
            return not any(key in settings_env or os.environ.get(key) for key in conflicts)
        if backend != "codex":
            return False

        from vibe.codex_config import get_codex_config_paths, read_codex_auth_state

        conflicts = {"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE", "CODEX_API_KEY"}
        if any(os.environ.get(key) for key in conflicts):
            return False
        state = read_codex_auth_state()
        if (
            state.get("has_api_key")
            or (not state.get("has_chatgpt_tokens") and not verified_oauth)
            or state.get("base_url")
        ):
            return False
        config_path, _ = get_codex_config_paths()
        try:
            if config_path.exists():
                try:
                    import tomllib  # type: ignore[attr-defined]
                except ImportError:  # pragma: no cover - Python < 3.11
                    import tomli as tomllib  # type: ignore[no-redef]
                config = tomllib.loads(config_path.read_text(encoding="utf-8"))
            else:
                config = {}
        except (OSError, ValueError):
            return False
        provider = config.get("model_provider") if isinstance(config, dict) else None
        return provider is None or provider == "openai"

    def _native_source_ready(
        self,
        backend: BackendName,
        source: ModelHubSourceConfig,
    ) -> bool:
        if not self._uses_default_native_cli_ready:
            return self.native_cli_ready(backend)
        return self._default_native_cli_ready(
            backend,
            verified_oauth=backend == "codex" and source.state.status == "active",
        )

    async def _resolve_turn(
        self,
        config: ModelHubConfig,
        backend: BackendName,
        requested_model: str,
        *,
        supply_channel: Literal["hub"] | None = None,
        reasoning_effort: str | None = None,
        launch_needs_person: bool = True,
    ) -> tuple[ModelHubConfig, ModelHubTurnResolution]:
        now = self.service.now()
        unavailable_source_ids = (
            await self.service._read_unavailable_native_sources(config, backend, required=True)
            if config.agents[backend].mode == "hub" else frozenset()
        )
        live_recovery = self.service.recovery_annotations(config)
        resolution = await asyncio.to_thread(
            lambda: resolve_model_hub_turn(
                config,
                backend,
                requested_model,
                now=now,
                unavailable_source_ids=unavailable_source_ids,
                supply_channel=supply_channel,
                reasoning_effort=reasoning_effort,
                live_recovery=live_recovery,
            )
        )
        # What needs the person is said once, by the gateway: refused here, the input would be tried again and held.
        # Not while a program's own sign-in heals: launched on the Hub, the program could never go back to it.
        launch_needs_person = launch_needs_person and not resolution.self_healing_hops(None)
        waitable = resolution.self_healing_hops("hub") or tuple(
            hop for hop in resolution.inspected_hops if launch_needs_person
            and hop.source is not None and hop.source.supply_channel == "hub" and not hop.structural_blocker
            and hop.source.state_for(hop.model_id).status in {"needs_action", "error"}
        )
        if self.turn_gateway is not None and resolution.source is None and waitable:
            # Preflight prepares the existing native delivery. Its first model
            # request owns recovery admission; no second startup wait/window.
            first = waitable[0]
            resolution = replace(
                resolution, channel="hub", source=first.source,
                target_model=first.model_id or requested_model,
            )
        return config, resolution

    async def cooling_own_sign_in(
        self, backend: BackendName, requested_model: str, reasoning_effort: str | None = None,
    ) -> ExactHopInspection | None:
        """The program's own sign-in this model waits for, when nothing serves it now and no Hub source heals."""

        try:
            config = await asyncio.to_thread(self.service.store.load)
            _, resolution = await self._resolve_turn(config, backend, requested_model, reasoning_effort=reasoning_effort)
        except Exception:
            logger.warning("Own sign-in wait is unavailable for %s", backend, exc_info=True)
            return None  # The launch reads the same settings and says what is wrong with them.
        cooling = [hop for hop in resolution.self_healing_hops("native_cli") if hop.retry_at]
        if resolution.channel == "direct" or resolution.source is not None or not cooling:
            return None
        return min(cooling, key=lambda hop: parse_model_hub_timestamp(hop.retry_at))

    async def goes_through_the_engine(
        self, backend: BackendName, requested_model: str, reasoning_effort: str | None = None,
    ) -> bool | None:
        """None: it cannot be told now. A way that is refused does not go there; the launch says what is wrong."""
        try:
            config = await asyncio.to_thread(self.service.store.load)
            _, resolution = await self._resolve_turn(config, backend, requested_model, reasoning_effort=reasoning_effort)
        except ModelHubError:
            return False
        except Exception:
            logger.warning("Whether %s goes through the Model Hub engine is not known", backend, exc_info=True)
            return None
        return resolution.source is not None and resolution.source.supply_channel == "hub"

    @staticmethod
    def _route_key(launch: ModelHubLaunch) -> tuple[BackendName, str]:
        return launch.backend, launch.requested_model

    @staticmethod
    def _direct_launch(backend: BackendName, requested_model: str) -> ModelHubLaunch:
        return ModelHubLaunch(
            backend=backend,
            channel="direct",
            requested_model=requested_model,
            target_model=requested_model,
            runtime_model=requested_model,
        )

    async def _source_prefix(self, source_id: str) -> str:
        adapter = self.service.adapter
        getter = getattr(adapter, "source_prefix", None)
        if callable(getter):
            value = getter(source_id)
            if asyncio.iscoroutine(value):
                value = await value
            if isinstance(value, str) and value:
                return value
        state_store = getattr(adapter, "state_store", None)
        state_getter = getattr(state_store, "get_source", None)
        if callable(state_getter):
            record = await asyncio.to_thread(state_getter, source_id)
            prefix = getattr(record, "prefix", None)
            if isinstance(prefix, str) and prefix:
                return prefix
        raise ModelHubError(
            "engine_down",
            status=503,
            turn_outcome=ENGINE_DOWN_TURN_OUTCOME,
        )

    async def _gateway_credentials(
        self,
        backend: BackendName,
        *,
        process_scope: Optional[str],
        turn_id: Optional[str],
        requested_model_id: Optional[str] = None,
        resolved_model_id: Optional[str] = None,
        source_id: Optional[str] = None,
        via_mapping: bool = False,
        gateway_request_model_id: Optional[str] = None,
        primary_origin: HopOrigin | None = None,
        hosted_tools: TurnHostedTools | None = None,
        request_scoped: bool | None = None,
        primary_identity: str | None = None,
        routing_effort: str | None = None,
        speed: str | None = None,
    ) -> tuple[str, str]:
        if self.turn_gateway is not None:
            if request_scoped is None:
                request_scoped = backend in {"codex", "opencode"}
            # Request-scoped handles use each request's wire effort, not
            # a selection frozen when the shared process was launched.
            if request_scoped:
                routing_effort = None
            return await self.turn_gateway.endpoint(
                backend,
                process_scope=process_scope,
                turn_id=turn_id,
                requested_model_id=requested_model_id,
                resolved_model_id=resolved_model_id,
                source_id=source_id,
                via_mapping=via_mapping,
                gateway_request_model_id=gateway_request_model_id,
                request_scoped=request_scoped,
                **({"primary_origin": primary_origin} if primary_origin is not None else {}),
                **({"routing_effort": routing_effort} if routing_effort else {}),
                **({"primary_identity": primary_identity} if primary_identity is not None else {}),
                **({"hosted_tools": hosted_tools} if hosted_tools is not None else {}),
                **({"speed": speed} if speed is not None else {}),
            )
        await self.service._ensure_engine_synced()
        status = await self.service._engine_call(self.service.adapter.start())
        if status.listen_port is None:
            raise ModelHubError(
                "engine_down",
                status=503,
                turn_outcome=ENGINE_DOWN_TURN_OUTCOME,
            )
        token = await self.service._engine_call(self.service.adapter.gateway_token())
        return f"http://{status.listen_host}:{status.listen_port}", token

    @staticmethod
    def _source_for_id(
        config: ModelHubConfig,
        source_id: object,
    ) -> ModelHubSourceConfig | None:
        if not isinstance(source_id, str):
            return None
        return next((source for source in config.sources if source.id == source_id), None)

    def _transition_context(
        self,
        current: ModelHubLaunch,
        config: ModelHubConfig,
    ) -> tuple[ModelHubLaunch | None, ModelHubSourceConfig | None, EventReason | None]:
        route_key = self._route_key(current)
        previous = self._last_launch.get(route_key)
        route_events = [
            event
            for event in self.service.events.list(limit=100)
            if event.get("agent") == current.backend and event.get("model_id") == current.requested_model
        ]
        pending_source: ModelHubSourceConfig | None = None
        pending_reason: EventReason | None = None
        for index, event in enumerate(route_events):
            if event.get("kind") != "cooldown":
                continue
            failed_source_id = event.get("from_source")
            consumed = any(
                (
                    newer.get("kind") == "switch"
                    and newer.get("from_source") == failed_source_id
                )
                or (
                    newer.get("kind") == "recover"
                    and newer.get("to_source") == failed_source_id
                )
                for newer in route_events[:index]
            )
            if not consumed:
                pending_source = self._source_for_id(config, failed_source_id)
                reason = event.get("reason")
                if reason in {"quota_exhausted", "rate_limited", "server_error", "network"}:
                    pending_reason = cast(EventReason, reason)
                break

        if previous is None:
            for event in route_events:
                if event.get("kind") == "cooldown":
                    source = self._source_for_id(config, event.get("from_source"))
                elif event.get("kind") in {"switch", "channel_switch"}:
                    if event.get("kind") == "channel_switch" and event.get("to_source") is None:
                        previous = self._direct_launch(
                            current.backend,
                            current.requested_model,
                        )
                        break
                    source = self._source_for_id(config, event.get("to_source"))
                else:
                    continue
                if source is not None:
                    previous = ModelHubLaunch(
                        backend=current.backend,
                        channel=cast(LaunchChannel, source.supply_channel),
                        requested_model=current.requested_model,
                        target_model=current.target_model,
                        runtime_model=current.runtime_model,
                        source_id=source.id,
                    )
                    break
        return previous, pending_source, pending_reason

    def _emit_transition(
        self,
        current: ModelHubLaunch,
        config: ModelHubConfig,
    ) -> None:
        previous, failed_source, failed_reason = self._transition_context(current, config)
        route_key = self._route_key(current)
        self._last_launch[route_key] = current
        current_source = self._source_for_id(config, current.source_id)
        if (
            failed_source is not None
            and failed_reason is not None
            and current_source is not None
            and failed_source.id != current_source.id
        ):
            self.service._emit_switch(
                agent=cast(EventAgent, current.backend),
                model_id=current.requested_model,
                failed_source=failed_source,
                failed_reason=failed_reason,
                source=current_source,
            )
        if previous is None:
            return
        if previous.channel == current.channel:
            return
        if "direct" in {previous.channel, current.channel}:
            return
        if {previous.channel, current.channel} != {"native_cli", "hub"}:
            return
        if (
            previous.source_id is None
            or current.source_id is None
            or previous.source_id != current.source_id
        ):
            return
        reason = failed_reason or ("recovery" if current.channel == "native_cli" else "manual")
        self.service._record_event(
            agent=cast(EventAgent, current.backend),
            kind="channel_switch",
            model_id=current.requested_model,
            reason=reason,
            from_source=previous.source_id,
            to_source=previous.source_id,
            from_label=current_source.display_name,
            to_label=current_source.display_name,
            now=self.service.now(),
        )

    async def _no_candidate_error(
        self,
        *,
        backend: BackendName,
        requested_model: str,
        process_scope: Optional[str],
        turn_id: Optional[str],
        listed_only: bool = False,
        reasoning_effort: str | None = None,
    ) -> ModelHubError:
        view = self.service.store.load()
        if listed_only:
            # A backend that addresses only listed rows cannot take a manual
            # Route retained for an id its list does not hold.
            view = self.service._clone_config(view)
            view.agents[backend].routes.pop(requested_model, None)
        projection_config, projection_resolution = self.service._inspect_terminal_chain(
            backend=backend,
            model_id=requested_model,
            config=view,
            unavailable_source_ids=await self.service._read_unavailable_native_sources(view, backend),
            reasoning_effort=reasoning_effort,
        )
        turn_outcome = self.service._produce_no_candidate_terminal_outcome(
            config=projection_config,
            resolution=projection_resolution,
        )
        facts = turn_outcome.supply_facts
        if facts is None:
            raise AssertionError("no-candidate outcome must carry supply facts")
        supply_state = facts.supply_state
        normalized_scope = (
            str(process_scope or "").strip()
            or f"{backend}:untracked"
        )
        if self.turn_gateway is not None:
            self.turn_gateway.correlation.mark_no_candidate(
                backend=backend,
                process_scope=normalized_scope,
                turn_id=turn_id,
                requested_model_id=requested_model,
                supply_state=supply_state,
                blockers=exact_hop_blockers(projection_resolution),
            )
        # An unlisted id is not a model of this backend, so it has no supply to
        # interrupt: the turn's own refusal is the whole report.
        if not is_unlisted_model_outcome(turn_outcome) and (
            not projection_resolution.matching_sources
            or projection_resolution.structural_blocker_reason is not None
        ):
            reason = cast(
                EventReason,
                supply_interruption_reason(projection_config, projection_resolution),
            )
            supply_key = (backend, requested_model)
            current_state = ("interrupted", reason)
            if self._last_supply_state.get(supply_key) != current_state:
                self.service._record_event(
                    agent=cast(EventAgent, backend),
                    kind="supply_interrupted",
                    model_id=requested_model,
                    reason=reason,
                    now=self.service.now(),
                )
                self._last_supply_state[supply_key] = current_state
        return ModelHubError(
            "mapping_target_unavailable",
            status=409,
            supply_state=supply_state,
            blockers=exact_hop_blockers(projection_resolution),
            turn_outcome=turn_outcome,
        )

    def mark_turn_finishing(self, turn_id: str) -> None:
        correlation = getattr(self.turn_gateway, "correlation", None)
        mark = getattr(correlation, "mark_turn_finishing", None)
        if callable(mark):
            mark(turn_id)

    def settle_turn(
        self,
        turn_id: str,
        *,
        settled_by: Optional[str],
        ts: str,
        mode: Optional[Literal["direct", "hub"]] = None,
    ) -> asyncio.Task[None] | None:
        def finish() -> None:
            if mode is not None:
                _TURN_MODE_WRITER.submit(self.service.note_turn_mode, turn_id, mode).add_done_callback(
                    _log_turn_mode_failure
                )
            if self.turn_gateway is not None:
                self.turn_gateway.correlation.settle(
                    turn_id,
                    settled_by=settled_by,
                    ts=ts,
                )

        if self.turn_gateway is not None:
            return self.turn_gateway.finalize_turn(turn_id, settled_by=settled_by, finish=finish)
        finish()
        return None

    def retire_process_scope(
        self,
        backend: BackendName,
        process_scope: str,
        *,
        terminal_turn_id: Optional[str] = None,
    ) -> None:
        if self.turn_gateway is not None:
            self.turn_gateway.correlation.retire_scope(
                backend,
                process_scope,
                terminal_turn_id=terminal_turn_id,
            )

    def local_source_filter_hooks(self, turn_id: Optional[str]) -> SourceFilterHooks | RewriteRunner | None:
        """The shared executor only when this Vibey Turn froze the experiment on.

        Pure lookup: detached previews neither activate a gateway nor issue credentials.
        """
        if self.turn_gateway is None:
            return None
        frozen = self.turn_gateway.correlation.turn_hosted_tools(turn_id)
        if frozen is None or not frozen.source_filter:
            return None
        rewrite = getattr(frozen, "rewrite", None)
        if rewrite is not None:
            return rewrite if {"read", "bash"}.intersection(rewrite.config.tools) else None
        return self.service.source_filter_hooks

    def has_proxied_hosted_candidate(self, turn_id: Optional[str], tool: str) -> bool:
        """Whether this Turn froze at least one enabled proxy executor for ``tool``.

        The executor order is a Turn fact held by the gateway correlation, not a
        mutable route flag.  Native-search recovery consults this read-only view
        before switching a hop; a tool with no proxy candidate keeps its existing
        retry/failure behavior.
        """

        if self.turn_gateway is None:
            return False
        frozen = self.turn_gateway.correlation.turn_hosted_tools(turn_id)
        if frozen is None:
            return False
        return any(slot.enabled for slot in frozen.executors.get(tool, ()))

    def snapshot(self) -> ModelHubConfig:
        """Load the configuration one turn resolves and launches against.

        A turn that passes this snapshot to every call below derives its launch
        and its runtime's launch inputs from one load, so a concurrent catalog
        change cannot split them.
        """
        return self.service.store.load()

    def turn_mode(self, backend: BackendName, *, config: ModelHubConfig | None = None) -> TurnMode:
        if backend not in MODEL_HUB_BACKENDS:
            return "direct"
        config = config if config is not None else self.service.store.load()
        return cast(TurnMode, config.agents[backend].mode)

    def _describe_launch(
        self, config: ModelHubConfig, backend: BackendName, requested_model: str,
        resolution: ModelHubTurnResolution,
        reasoning_effort: str | None = None,
    ) -> ModelHubLaunch:
        """Route facts only, shared by production activation and read-only diagnostics."""
        source = resolution.source
        if source is None:
            raise ModelHubError("mapping_target_unavailable", status=409)
        model = next((model for model in config.agents[backend].models if model.id == requested_model), None)
        hub = source.supply_channel != "native_cli"
        max_output_tokens = model.max_output_tokens if model is not None else None
        if backend == "vibey" and hub and is_openrouter_source(source) and max_output_tokens is not None:
            max_output_tokens = min(max_output_tokens, OPENROUTER_MAX_OUTPUT_TOKENS)
        # Capability read only: the resolver already chose this exact Source and transport member.
        metadata = route_metadata(resolution) if hub else {}
        levels = metadata.get("family_efforts")
        if (levels and source.kind == "api_key" and metadata.get("family_id") == resolution.target_model
                and reasoning_effort and reasoning_effort not in levels):
            # A real bare endpoint can carry an unmatched native effort. Do
            # not drop a saved choice just because no sibling encodes it.
            levels = [*levels, reasoning_effort]
        return ModelHubLaunch(
            backend=backend, channel="hub" if hub else "native_cli",
            requested_model=requested_model, target_model=resolution.target_model,
            runtime_model=resolution.target_model, source_id=source.id,
            context_window=model.context_window if model is not None else None,
            max_output_tokens=max_output_tokens,
            supports_tools=model.supports_tools if model is not None else None,
            supports_reasoning=True if levels else model.supports_reasoning if model is not None else None,
            reasoning_efforts=(tuple(levels) if levels else
                tuple(model.reasoning_efforts) if model is not None and model.supports_reasoning is not False else ()
            ),
            protocol=source.protocol if hub else None,
            provider=source.vendor if hub else None,
            google_subscription=hub and source.kind == "subscription" and source.protocol == "google",
            cache_ttl=resolution.cache_ttl if hub else None,
            cache_ttl_wire=resolution.cache_ttl_wire if hub else False,
            developer_instructions_wire=resolution.developer_instructions_wire if hub else False,
            responses_reasoning=(
                _replayed_reasoning(source, to_relays=not getattr(self.service.adapter, "older_engine_serves", False))
                if backend == "vibey" and source.kind == "api_key" and source.protocol == "openai_responses" else None
            ),
            supports_images=(
                "image" in model.input_modalities if hub and model is not None and model.input_modalities else None
            ),
            source_identity=identity_digest(source) if hub else None,
            context_price_steps=(self.service.context_price_steps(resolution.target_model) if backend == "vibey" else ()),
        )

    @staticmethod
    async def _with_listed_context(launch: ModelHubLaunch, source: ModelHubSourceConfig) -> ModelHubLaunch:
        """Vibey budgets the Turn itself: a row without a length takes the one its Source lists for the model.

        A native CLI knows its models or keeps its own default. The Source is the one the Turn starts on; like a
        row's own number, the length does not change when the gateway falls back within a request.
        """
        if launch.backend != "vibey" or launch.context_window is not None:
            return launch
        listed = await asyncio.to_thread(listed_context, source, launch.target_model)
        return replace(launch, context_window=listed) if (listed or 0) >= _LISTED_CONTEXT_MIN else launch

    async def describe_vibey_request(self, requested_model: str, *, reasoning_effort: str | None = None) -> ModelHubLaunch:
        """Describe current supply without activating a gateway, issuing credentials or emitting events.

        The inert address and token are explicit unbound placeholders for wire preparation, not credentials.
        Unlike resolve(), an unavailable route does not update supply state or hold a Session's input.
        """
        config = await asyncio.to_thread(self.snapshot)
        if config.agents["vibey"].mode != "hub" or self.turn_gateway is None:
            raise ModelHubError("mapping_target_unavailable", status=409)
        requested_model = str(requested_model or "").strip()
        config, resolution = await self._resolve_turn(config, "vibey", requested_model, reasoning_effort=reasoning_effort)
        if resolution.source is None or resolution.source.supply_channel != "hub":
            raise ModelHubError("mapping_target_unavailable", status=409)
        description = self._describe_launch(config, "vibey", requested_model, resolution, reasoning_effort)
        description = await self._with_listed_context(description, resolution.source)
        frozen = await asyncio.to_thread(
            self.service.freeze_turn_hosted_tools, config,
            primary_source_id=resolution.source.id, primary_model_id=resolution.target_model,
        )
        hosted = await asyncio.to_thread(
            self.service.hosted_tools_for_hop, resolution.source, resolution.target_model, frozen,
        )
        return replace(
            description, hosted_tools=hosted,
            gateway_base_url="http://request-preview.invalid/vibey", gateway_token="auth-unbound",
        )

    async def resolve(
        self,
        backend: BackendName,
        requested_model: str,
        *,
        process_scope: Optional[str] = None,
        turn_id: Optional[str] = None,
        config: ModelHubConfig | None = None,
        speed: Optional[str] = None,
        reasoning_effort: str | None = None,
        in_topic: bool = False,
        prefer_hub: bool = False,
    ) -> ModelHubLaunch:
        """``speed`` is the processing tier this resolution asks for (``"fast"`` or None).

        The gateway turn it opens or continues runs its next requests at that tier.
        """

        requested_model = str(requested_model or "").strip()
        if backend not in MODEL_HUB_BACKENDS:
            return self._direct_launch(backend, requested_model)
        config = config if config is not None else self.service.store.load()
        if backend == "vibey" and (
            config.agents[backend].mode != "hub" or self.turn_gateway is None
        ):
            # An in-process consumer requires the routing gateway, including
            # failover and served-hop attribution; the raw engine is not one.
            raise ModelHubError("mapping_target_unavailable", status=409)
        config, resolution = await self._resolve_turn(
            config,
            backend,
            requested_model,
            reasoning_effort=reasoning_effort,
            # A topic shows no failure of a Turn, so there the message comes back as not sent instead.
            launch_needs_person=not in_topic,
        )
        if prefer_hub and resolution.channel == "native_cli":
            _, on_hub = await self._resolve_turn(
                config, backend, requested_model, reasoning_effort=reasoning_effort,
                supply_channel="hub", launch_needs_person=False,
            )
            resolution = on_hub if on_hub.source is not None else resolution
        if resolution.channel == "direct":
            launch = self._direct_launch(backend, requested_model)
            self._emit_transition(launch, config)
            return launch
        if resolution.source is None:
            raise await self._no_candidate_error(
                backend=backend,
                requested_model=requested_model,
                process_scope=process_scope,
                turn_id=turn_id,
                reasoning_effort=reasoning_effort,
            )

        target_model = resolution.target_model
        source = resolution.source
        description = self._describe_launch(config, backend, requested_model, resolution, reasoning_effort)
        description = await self._with_listed_context(description, source)
        self._last_supply_state[(backend, requested_model)] = ("ok", None)
        if source.supply_channel == "native_cli":
            if self.service.revocations.list():
                try:
                    await self.service._ensure_engine_synced()
                except ModelHubError:
                    # Native launch is independent; the durable journal retries later.
                    pass
            retry_state = source.state_for(description.target_model)
            launch = replace(
                description,
                settlement_generation=self.service._reserve_settlement_generation(
                    source.id, source=source, model_id=description.target_model,
                ),
                # Selection already checked the deadline; hold the exact pause the
                # native request can clear. This is not part of client reuse.
                native_retry_state=retry_state if retry_state.status == "cooldown" else None,
            )
            if self.turn_gateway is not None:
                self.turn_gateway.correlation.begin_native_attempt(
                    backend=backend,
                    process_scope=str(process_scope or "").strip() or f"{backend}:untracked",
                    turn_id=turn_id,
                    requested_model_id=requested_model,
                    source_id=source.id,
                    resolved_model_id=target_model,
                    via_mapping=False,
                )
        else:
            runtime_model = (
                requested_model
                if self.turn_gateway is not None and backend == "codex"
                else target_model
            )
            identity = identity_digest(source)
            # A turn's first resolution freezes its hosted tools, executor
            # orders and image models; later attempts of the turn keep them
            # (settings apply from the next turn) and recompute only their
            # hop's own facts.
            frozen = (
                self.turn_gateway.correlation.turn_hosted_tools(turn_id)
                if backend == "vibey" and self.turn_gateway is not None
                else None
            )
            if backend == "vibey" and frozen is None:
                # Vibey owns this scope (vibey:<actual Session id>); never infer
                # identity from a parent, title, active Session or requested model.
                session_id = (
                    process_scope[len("vibey:"):] if process_scope and process_scope.startswith("vibey:") else None
                )
                frozen = await asyncio.to_thread(
                    self.service.freeze_turn_hosted_tools, config, session_id=session_id, turn_id=turn_id,
                    primary_source_id=source.id, primary_model_id=target_model,
                )
            hosted_tools = (
                await asyncio.to_thread(self.service.hosted_tools_for_hop, source, target_model, frozen)
                if frozen is not None
                else {}
            )
            route_origin = (
                HopOrigin(source.vendor, source.protocol, target_model, source.id, identity)
                if backend == "vibey" else None
            )
            gateway_base_url, gateway_token = await self._gateway_credentials(
                backend,
                process_scope=str(process_scope or "").strip() or f"{backend}:untracked",
                # OpenCode's request-scoped plugin carries per-request
                # {"avibe_route_id", "avibe_turn_id"} on primary turns only; the
                # registry verifies credential ownership, active turn membership,
                # and exact prepared route equality before crediting any attempt.
                turn_id=turn_id,
                requested_model_id=requested_model,
                resolved_model_id=target_model,
                source_id=source.id,
                via_mapping=False,
                gateway_request_model_id=runtime_model,
                primary_origin=route_origin,
                primary_identity=identity,
                # The executor endpoint runs only what the turn froze.
                hosted_tools=frozen,
                speed=normalized_speed(speed),
                routing_effort=reasoning_effort,
            )
            if self.turn_gateway is None:
                prefix = await self._source_prefix(source.id)
                runtime_model = f"{prefix}/{target_model}"
            request_metadata: dict[str, str] = {}
            if self.turn_gateway is not None and backend in {"codex", "opencode"}:
                request_metadata = self.turn_gateway.correlation.gateway_request_metadata(
                    backend=backend,
                    token=gateway_token,
                    turn_id=turn_id,
                    route=PreparedGatewayRoute(
                        requested_model_id=requested_model,
                        resolved_model_id=target_model,
                        source_id=source.id,
                        gateway_request_model_id=runtime_model,
                        primary_origin=route_origin,
                        primary_identity=identity,
                    ),
                )
            elif self.turn_gateway is not None and backend == "vibey" and str(turn_id or "").strip():
                # Vibey names its turn on every gateway request (HopResolution.request_headers).
                request_metadata = {VIBEY_TURN_HEADER: str(turn_id).strip()}
            launch = replace(
                description,
                runtime_model=runtime_model,
                gateway_base_url=gateway_base_url,
                gateway_token=gateway_token,
                gateway_request_metadata=request_metadata,
                hosted_tools=hosted_tools,
            )
        self._emit_transition(launch, config)
        return launch

    async def resolve_hop(
        self,
        requested_model: str,
        *,
        process_scope: str,
        turn_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Resolve Vibey's endpoint without any native CLI overlay."""

        launch = await self.resolve(
            "vibey", requested_model, process_scope=process_scope, turn_id=turn_id,
        )
        return launch.to_hop_resolution()

    async def resolve_opencode_overlay_launch(
        self,
        overlay: OpenCodeOverlay,
        requested_model: str,
        *,
        config: ModelHubConfig | None = None,
        turn_id: Optional[str] = None,
    ) -> ModelHubLaunch:
        """Activate the exact source snapshot used to build an overlay."""

        normalized_turn_id = str(turn_id or "").strip() or None
        snapshot = config
        launch = next(
            (item for item in overlay.launches if item.requested_model == requested_model),
            None,
        )
        if launch is None:
            config = snapshot if snapshot is not None else self.service.store.load()
            if all(model.id != requested_model for model in config.agents["opencode"].models):
                # The overlay holds launches only for listed rows.
                raise await self._no_candidate_error(
                    backend="opencode",
                    requested_model=requested_model,
                    process_scope="opencode:shared-server",
                    turn_id=normalized_turn_id,
                    listed_only=True,
                )
            config, resolution = await self._resolve_turn(
                config,
                "opencode",
                requested_model,
                supply_channel="hub",
                launch_needs_person=False,
            )
            if resolution.source is None:
                raise await self._no_candidate_error(
                    backend="opencode",
                    requested_model=requested_model,
                    process_scope="opencode:shared-server",
                    turn_id=normalized_turn_id,
                )
            raise ModelHubError("mapping_target_unavailable", status=409)
        if (
            normalized_turn_id is not None
            and self.turn_gateway is not None
            and launch.gateway_token
            and launch.source_id
        ):
            correlation = getattr(self.turn_gateway, "correlation", None)
            if (
                correlation is not None
                and correlation.authenticates("opencode", launch.gateway_token)
                and correlation.credential_scope("opencode", launch.gateway_token) == "opencode:shared-server"
            ):
                token = correlation.credentials(
                    "opencode",
                    "opencode:shared-server",
                    normalized_turn_id,
                    request_scoped=True,
                )
                if token == launch.gateway_token:
                    route = PreparedGatewayRoute(
                        requested_model_id=launch.requested_model,
                        resolved_model_id=launch.target_model,
                        source_id=launch.source_id,
                        gateway_request_model_id=launch.runtime_model,
                        primary_identity=launch.source_identity,
                    )
                    correlation.prepare_gateway_turn(
                        backend="opencode",
                        token=token,
                        turn_id=normalized_turn_id,
                        requested_model_id=launch.requested_model,
                        resolved_model_id=launch.target_model,
                        source_id=launch.source_id,
                        via_mapping=False,
                        gateway_request_model_id=launch.runtime_model,
                        primary_identity=launch.source_identity,
                    )
                    request_metadata = correlation.gateway_request_metadata(
                        backend="opencode",
                        token=token,
                        turn_id=normalized_turn_id,
                        route=route,
                    )
                    if request_metadata:
                        launch = replace(launch, gateway_request_metadata=request_metadata)
        config = snapshot if snapshot is not None else self.service.store.load()
        self._emit_transition(launch, config)
        return launch

    async def record_native_success(self, context: Any) -> None:
        """Settle a verified native result, not a launch, probe or Hub response."""

        launch = launch_for_context(context)
        if (
            launch is None or launch.channel != "native_cli" or not launch.source_id
            or launch.native_retry_state is None or launch.settlement_generation is None
            or getattr(context, _CONTEXT_FAILURE_RECORDED_ATTR, False)
        ):
            return
        await self.service.record_native_recovery(
            launch.source_id, launch.native_retry_state, launch.settlement_generation,
            backend=cast(EventAgent, launch.backend), model_id=launch.requested_model, target_model_id=launch.target_model,
        )

    async def record_native_failure(
        self, context: Any, diagnostic: str, *, error_kind: str | None = None
    ) -> bool:
        """Record a terminal source failure for the next per-turn resolution.

        The method name is retained for existing backend call sites; Hub launches
        use the same cooldown state so the next turn can select a backup source.
        A Hub turn's record keeps the backend's typed ``error_kind``, when it
        has one, beside its diagnostic.
        """

        launch = launch_for_context(context)
        if launch is None or launch.channel not in {"native_cli", "hub"} or not launch.source_id:
            return False
        if getattr(context, _CONTEXT_FAILURE_RECORDED_ATTR, False):
            return False
        if launch.channel == "hub" and self.turn_gateway is not None:
            turn_id = str(
                (getattr(context, "platform_specific", None) or {}).get(
                    "turn_token"
                )
                or ""
            ).strip()
            self.turn_gateway.correlation.fail_hub_attempt(
                turn_id, error_kind=error_kind, diagnostic=diagnostic
            )
            setattr(context, _CONTEXT_FAILURE_RECORDED_ATTR, True)
            return False
        decision: ResolutionDecision | None
        if launch.channel == "native_cli":
            reason = error_kind if error_kind is not None else _NATIVE_TERMINALS.get(diagnostic.strip())
            delay = _NATIVE_DELAYS.get(reason)
            decision = ResolutionDecision("fallback", reason=reason, cooldown_seconds=delay) if delay else None
        elif _NATIVE_QUOTA_RE.search(diagnostic):
            decision = ResolutionDecision("fallback", reason="quota_exhausted", cooldown_seconds=300)
        elif _NATIVE_RATE_RE.search(diagnostic):
            decision = ResolutionDecision("fallback", reason="rate_limited", cooldown_seconds=60)
        elif _SERVER_ERROR_RE.search(diagnostic):
            decision = ResolutionDecision("fallback", reason="server_error", cooldown_seconds=30)
        elif _NETWORK_ERROR_RE.search(diagnostic):
            decision = ResolutionDecision("fallback", reason="network", cooldown_seconds=30)
        else:
            decision = None
        if launch.channel == "native_cli" and self.turn_gateway is not None:
            turn_id = str(
                (getattr(context, "platform_specific", None) or {}).get(
                    "turn_token"
                )
                or ""
            ).strip()
            self.turn_gateway.correlation.fail_native_attempt(
                turn_id,
                reason=(
                    decision.reason
                    if decision is not None and decision.reason is not None
                    else "unclassified_error"
                ),
            )
        if decision is None:
            return False
        config = self.service.store.load()
        source = next((item for item in config.sources if item.id == launch.source_id), None)
        if source is None:
            return False
        _reason, persisted = await self.service._settle_fallback_source(
            source,
            decision,
            backend=launch.backend,
            model_id=launch.requested_model, target_model_id=launch.target_model,
            settlement_generation=launch.settlement_generation,
        )
        setattr(context, _CONTEXT_FAILURE_RECORDED_ATTR, True)
        return persisted

    async def prepare_opencode_overlay(
        self,
        *,
        config: ModelHubConfig | None = None,
    ) -> OpenCodeOverlay | None:
        config = config if config is not None else self.service.store.load()
        agent = config.agents["opencode"]
        if agent.mode == "direct":
            return None
        checked = tuple(agent.menu.checked if agent.menu is not None else ())
        gateway_base_url, gateway_token = await self._gateway_credentials(
            "opencode",
            process_scope="opencode:shared-server",
            turn_id=None,
        )
        base_url = _provider_base_url(gateway_base_url)
        providers: dict[str, dict[str, Any]] = {}

        def ensure_provider(native_protocol: str) -> tuple[str, dict[str, Any]]:
            provider_spec = _OPENCODE_PROTOCOL_PROVIDERS.get(native_protocol)
            if provider_spec is None:
                raise ModelHubError("mapping_target_unavailable", status=409)
            provider_id = provider_spec["id"]
            provider = providers.setdefault(
                provider_id,
                {
                    "name": provider_spec["name"],
                    "npm": provider_spec["npm"],
                    # The gateway bounds every wait for a provider itself, and for its engine it may wait for hours.
                    "options": {"apiKey": gateway_token, "baseURL": base_url, "headerTimeout": False},
                    "models": {},
                },
            )
            return provider_id, provider

        if not checked:
            ensure_provider("openai_responses")

        model_provider_ids: list[tuple[str, str]] = []
        projected_identifiers: list[str] = []
        available_identifiers: list[str] = []
        launches: list[ModelHubLaunch] = []
        for identifier in dict.fromkeys(checked):
            backend_model = next(
                model for model in agent.models if model.id == identifier
            )
            config, resolution = await self._resolve_turn(
                config,
                "opencode",
                identifier,
                supply_channel="hub",
            )
            overlay_provider_id, provider = ensure_provider(
                backend_model.native_protocol or ""
            )
            runtime_model = identifier
            projected_model = project_opencode_public_model(backend_model)
            projected_model["id"] = runtime_model
            projected_identifiers.append(identifier)
            model_provider_ids.append((identifier, overlay_provider_id))
            if resolution.source is not None:
                candidate = (
                    resolution.candidate_hops[0] if resolution.candidate_hops
                    else next(hop for hop in resolution.inspected_hops if hop.source_id == resolution.source.id)
                )
                if candidate.source is None or candidate.model_id is None:
                    provider["models"][identifier] = projected_model
                    continue
                identity = identity_digest(candidate.source)
                request_metadata: dict[str, str] = {}
                if self.turn_gateway is not None:
                    route = PreparedGatewayRoute(
                        requested_model_id=identifier,
                        resolved_model_id=candidate.model_id,
                        source_id=candidate.source.id,
                        gateway_request_model_id=runtime_model,
                        primary_identity=identity,
                    )
                    correlation = getattr(self.turn_gateway, "correlation", None)
                    if correlation is not None:
                        prepare_gateway_turn = getattr(correlation, "prepare_gateway_turn", None)
                        if callable(prepare_gateway_turn):
                            prepare_gateway_turn(
                                backend="opencode",
                                token=gateway_token,
                                turn_id=None,
                                requested_model_id=identifier,
                                resolved_model_id=candidate.model_id,
                                source_id=candidate.source.id,
                                via_mapping=False,
                                gateway_request_model_id=runtime_model,
                                primary_identity=identity,
                            )
                        request_metadata = correlation.gateway_request_metadata(
                            backend="opencode",
                            token=gateway_token,
                            turn_id=None,
                            route=route,
                        )
                    if request_metadata:
                        # OpenCode sends this only to Avibe's loopback gateway;
                        # the gateway consumes it and never forwards it upstream.
                        projected_model["headers"] = {
                            "x-avibe-opencode-route": json.dumps(
                                request_metadata, ensure_ascii=True, separators=(",", ":")
                            )
                        }
                provider["models"][identifier] = projected_model
                available_identifiers.append(identifier)
                launches.append(
                    ModelHubLaunch(
                        backend="opencode",
                        channel="hub",
                        requested_model=identifier,
                        target_model=candidate.model_id,
                        runtime_model=runtime_model,
                        source_id=candidate.source.id,
                        gateway_base_url=gateway_base_url,
                        gateway_token=gateway_token,
                        gateway_request_metadata=request_metadata,
                        protocol=candidate.source.protocol,
                        provider=candidate.source.vendor,
                        source_identity=identity,
                    )
                )
            else:
                provider["models"][identifier] = projected_model

        content = (
            json.dumps(
                {
                    "$schema": "https://opencode.ai/config.json",
                    "enabled_providers": list(providers),
                    "provider": providers,
                },
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode()
        content_hash = hashlib.sha256(content).hexdigest()
        self._secure_write_overlay(content)
        return OpenCodeOverlay(
            path=self.overlay_path,
            content_hash=content_hash,
            content=content,
            provider_ids=tuple(providers),
            model_provider_ids=tuple(model_provider_ids),
            checked_identifiers=tuple(projected_identifiers),
            available_identifiers=tuple(available_identifiers),
            launches=tuple(launches),
        )

    def _secure_write_overlay(self, content: bytes) -> None:
        # ``mode=0o700`` on the directory is this method's own concern; the file is
        # 0600 by ``write_atomic``.
        self.overlay_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            if self.overlay_path.read_bytes() == content:
                return
        except FileNotFoundError:
            pass
        write_atomic(self.overlay_path, content)


def opencode_requested_model_for_overlay(
    model: str | None,
    overlay: OpenCodeOverlay | None,
) -> str | None:
    if overlay is None:
        return model
    candidate = str(model or "").strip()
    if not candidate:
        if not overlay.available_identifiers:
            raise ModelHubError("mapping_target_unavailable", status=409)
        return overlay.available_identifiers[0]
    # A selection no menu row names is still the turn's request: the launch
    # resolution refuses it with the copy that says why.
    return opencode_menu_model_id(candidate, overlay.checked_identifiers)


def opencode_model_for_overlay(
    model: str | None,
    overlay: OpenCodeOverlay | None,
) -> str | None:
    requested_model = opencode_requested_model_for_overlay(model, overlay)
    if overlay is None or requested_model is None:
        return requested_model
    provider_id = dict(overlay.model_provider_ids).get(requested_model)
    if provider_id is None:
        raise ModelHubError("mapping_target_unavailable", status=409)
    return f"{provider_id}/{requested_model}"


def opencode_model_catalog_for_overlay(
    overlay: OpenCodeOverlay,
) -> dict[str, Any]:
    """Project the private overlay into the model metadata needed by its turn."""

    payload = json.loads(overlay.content)
    return {
        "providers": [
            {
                "id": provider_id,
                "models": (
                    provider.get("models", {})
                    if isinstance(provider, dict)
                    else {}
                ),
            }
            for provider_id in overlay.provider_ids
            for provider in [payload.get("provider", {}).get(provider_id, {})]
        ],
        "default": {},
    }
