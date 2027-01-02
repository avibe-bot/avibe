"""Model Hub aggregate service used by REST routes and backend injection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import operator
import re
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MethodType
from typing import Any, Awaitable, Callable, Collection, Final, Iterable, Iterator, Literal, Mapping, NamedTuple, Optional, Protocol, Sequence, cast
from urllib.parse import urlsplit

from sqlalchemy import func, literal_column, select

from config import paths
from config.model_hub_snapshot import freeze_model_hub
from config.v2_config import (
    CONFIG_LOCK,
    hosted_tool_setting,
    KEYLESS_EXA_DISPLAY_NAME,
    KEYLESS_EXA_SOURCE_ID,
    KEYLESS_EXA_SERVICE_ID,
    MODEL_HUB_BACKENDS,
    MODEL_HUB_NATIVE_BACKENDS,
    ModelHubAgentSupplyConfig,
    ModelHubBackendModelConfig,
    ModelHubConfig,
    is_model_hub_model_id,
    model_hub_fixed_menu_ids,
    ModelHubHostedToolConfig,
    ModelHubMenuConfig,
    ModelHubModelConfig,
    ModelHubRouteConfig,
    ModelHubRouteHopConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
    ModelHubSourceUsageConfig,
    V2Config,
    AGENT_CREDENTIAL_SECTIONS,
    config_recovery_refusal,
    normalize_storable_backend_model_text,
    normalize_model_hub_base_url,
    normalize_model_hub_vendor_id,
    model_hub_keyless_exa_source,
    model_hub_builtin_source,
    model_hub_builtin_sources,
    model_hub_search_service,
    normalized_model_hub_override,
    validate_model_hub_protocol_vendor,
    validate_model_hub_source_client_nonce,
)
from core.agent_auth_service import BackendLoginInProgressError
from core.agent_core.ai.openai_chat import tool_reasoning_history
from core.agent_core.ai.registry import sent_effort
from core.agent_core.messages import HostedCost
from core.folder_health import FolderTimeout, read_folder, read_folder_sync, side_by_side
from core.model_hub_engine_manifest import EngineManifestError, release_revision
from core.os_errors import format_os_errno, local_error_detail
from core.services.settings import default_config
from storage.db import get_cached_sqlite_engine
from storage.models import MESSAGE_TURN_ID_SQL, agent_sessions, messages
from storage.source_filter_log import SQLiteRewriteLogSink
from vibe.backend_model_catalog import (
    ImageModelSpec,
    PROTOCOL_REASONING_EFFORT_DEFAULTS,
    builtin_display_name,
    bundled_catalog_wire_efforts_by_model,
    bundled_client_presets_once,
    bundled_provider_overlay,
    hosted_tool_spec,
    provider_image_models,
)
from vibe.i18n import t as i18n_t
from vibe.model_hub_runtime.client import RESPONSE_TOO_LARGE
from vibe.model_hub_runtime.api_key_vendors import (
    api_key_vendor_catalog,
    api_key_vendor_entry,
    catalog_api_key_vendor_label,
    is_official_api_key_endpoint,
    official_api_key_hosts,
    pinned_api_key_protocol,
    search_service,
)

from .adapter import (
    ApiKeyModelsCheck,
    ENGINE_TRANSPORT_TIMEOUT_SECONDS,
    DiscoveredModel,
    EngineAdapter,
    EngineEnsureResult,
    EngineHealth,
    EngineStatus,
    InvokeCancelledError,
    InvokeHandle,
    OAuthFlowState,
    OAuthSubmissionRejectedError,
    OriginNotAllowedError,
    RawCallOutcome,
    RawOutcomeKind,
    RetainedMaterialDisposition,
    RuntimePlatformUnsupportedError,
    ObservationDiscovery,
    ObservationOutcome,
    MODEL_PROTOCOLS,
    SignInRequired,
    SubscriptionRecovery,
    SourceObservation,
    SearchCredentialCheck,
    SourceBinding,
    make_source_observation,
    validate_source_observation,
)
from .address_repair import (
    AddressRepair,
    payload_carries_credential_address,
    payload_carries_google_model_prefix,
    repair_credential_addresses,
    repair_google_model_prefixes,
)
from .async_owner import await_owned_task, run_owned_in_thread
from .catalog_admission import (
    admissible_backend_model,
    backend_model_admission_error,
)
from .classification import (
    ResolutionDecision,
    classify_outcome,
    machine_codes_name_model,
    names_model_refusal,
    source_settlement_allowed,
    source_settlement_rule,
    terminal_outcome_category,
)
from .events import (
    BoundedEventLog,
    EventAgent,
    EventReason,
    build_resolution_event,
    contains_credential_material,
)
from .capability_evidence import (
    CapabilityEvidenceStore,
    EvidenceFeature,
    EvidenceRecord,
    identity_digest,
    utc_text,
)
from .errors import ModelDiscoveryError
from .evidence_rules import LearnedEvidence
from .evidence_rules import learn as learn_from_rejection
from .evidence_rules import wire_effort
from .hosted_admission import PIN_UNAVAILABLE_CODE, HostedContent, admits, hosted_content, thread_mode
from .hosted_executor import (
    EXECUTOR_RESPONSE_MAX_BYTES,
    ExecutorCall,
    ExecutorCallRefused,
    ExecutorResponseRefused,
    ResponsesStreamReader,
    anthropic_result,
    google_result,
    call_timeout,
    executor_request,
    executor_streams,
    Failure,
    failed_record,
    failure,
    parse_call,
    provider_charges,
    responses_result,
)
from .hosted_images import (
    IMAGE_RESPONSE_MAX_BYTES,
    IMAGE_TIMEOUT_SECONDS,
    image_request,
    image_result,
    parse_image_call,
    unsupported_argument,
)
from .hosted_turn import ExecutorSlot, TurnHostedTools
from . import hosted_tools as hosted_tools_module
from .search_services import ServiceCooldowns
from .source_filter_log import set_sink as set_rewrite_log_sink
from .source_filter import SOURCE_FILTER_TOOLS, SourceFilterHooks, filtered_call, record_for
from .source_filter_rewrite import RewriteRunner
from .search_chain import SearchChain
from .hosted_tools import (
    IMAGE_CALL,
    ExecutorCandidate,
    HostedEvidence,
    HostedToolSettingRefused,
    admitted_image,
    apply_hosted_tool_put,
    clear_request,
    UNKNOWN_ENGINE_RELEASE,
    executor_candidate,
    executor_vendors,
    freeze_turn_tools,
    hop_hosted_tools,
    hosted_tools_status,
    refused_executors,
    retained_image_model_ids,
)
from .identifiers import (
    OPENCODE_PROVIDER_BY_NATIVE_PROTOCOL,
    canonical_model_id,
    normalized_model_id,
    opencode_menu_model_candidates,
    opencode_menu_model_id,
)
from .migration import (
    MigrationConflictError,
    MigrationCredentialsInvalidError,
    MigrationReauthorizationRequiredError,
    apply_native_migration,
    prepare_takeover_reauthentication,
    recover_native_migration,
    settle_absent,
    scan_native_configs,
)
from .migration_journal import NativeTakeoverJournal, TakeoverStateError
from .oauth import (
    NativeOAuthAdapter,
    NativeOAuthUnavailableError,
    OAuthAdapter,
    OAuthChannel,
    OAuthFlowBinding,
    OAuthFlowRegistry,
    UnavailableNativeOAuthAdapter,
)
from .pricing import (
    VALUE_WINDOW_DAYS,
    PriceTable,
    context_price_steps,
    hosted_response_cost,
    load_price_table,
    quota_values,
)
from . import card_action
from .card_fences import CardFences
from .balance import BalanceBook
from .quota import QuotaSourceRef, SubscriptionQuotaCache, SubscriptionQuotaError
from .provenance import (
    PROVENANCE_WRITE_COALESCE_SECONDS,
    REQUEST_NONFALLBACK_TURN_OUTCOME,
    BoundedProvenanceStore,
    ENGINE_DOWN_TURN_OUTCOME,
    ExactHopBlocker,
    HopOrigin,
    QuotaCutEvidence,
    ServedHopHeaderTooLarge,
    TurnCorrelationRegistry,
    TurnOutcomeProjectionInput,
    TurnUpstreamFailure,
    exact_hop_blockers,
    no_candidate_decision,
    produce_turn_outcome,
    quota_cut_or_none,
    supply_blocker_reason,
)
from .opaque_provenance import OpaqueProvenanceRegistry, compacted_pasts, filter_opaque_history, without_compacted_pasts
from .fast_mode import FAST_SPEED, FastModeCatalog, FastTierObservations, load_fast_mode_catalog
from .request import ModelHubRequest, OpeningTurn, without_opaque_history
from .reasoning_tiers import catalog_wire_efforts, ordered_efforts, rederive_persisted_tiers, resolve_reasoning_tiers
from .source_probe import provider_response
from .stream_wire import ProtocolSSEState, ProtocolUsageReport
from .member_declarations import annotate_source, display_candidates, member_metadata, record_context, record_listing, route_metadata
from .relay_families import listed_by_subscriptions, offered_models, relay_families
from .registered_models import RegisteredModels, registered_picker_config
from .resolver import (
    ExactHopInspection,
    BackendName,
    ModelHubTurnResolution,
    SourceRecoveryAnnotation,
    allowed_origins,
    effective_model_route,
    inspect_exact_hop,
    matching_v1_model_id as _matching_v1_model_id,
    parse_model_hub_timestamp,
    resolve_model_hub_turn,
    source_after_cooldown_recovery,
    source_eligible_for_backend,
    source_model_retired,
    source_supports_passthrough,
    source_runnable,
    unreadable_source_view,
    validate_cache_ttl_override,
)
from .revocations import CredentialRevocationJournal, PendingCredentialRevocation, RevocationOperation
from .retry import (
    AWAY_REASONS,
    ENGINE_BUSY_SECONDS,
    ENGINE_DOES_NOT_START,
    ENGINE_HAS_NO_ROOM,
    ENGINE_IS_REPLACED,
    ENGINE_MISSING,
    ENGINE_MISSING_RETRY_SECONDS,
    ENGINE_SOON_SECONDS,
    ENGINE_TRIES_APART_SECONDS,
    ENGINE_WAIT_INSIDE_CLAUDE_SECONDS,
    RECOVERY_ADMISSION_MARGIN_SECONDS,
    RECOVERY_EXHAUSTED_CODE,
    RecoveryPolicy,
    PersonQuestion,
    RecoveryRequest,
    RETRY_DELAYS,
    attempt_quota_cut,
    blocked_quota_cut,
    quota_notice,
    quota_reset_evidence,
    source_identity,
)
from .usage import (
    USAGE_DEFAULT_WINDOW_DAYS,
    USAGE_WINDOW_KEYS,
    BoundedUsageLedger,
    ServiceCatalogEntry,
    SourceIdentity,
    UsageWriter,
    local_usage_day,
)
from .config_store import (
    AttemptObserver,
    CredentialCleanupUnsettledError,
    EngineUnavailableError,
    HandleSettlement,
    HandleTerminationOrigin,
    ModelHubConfigStore,
    ModelHubError,
    ResolvedInvocation,
    UnavailableEngineAdapter,
    V2ModelHubConfigStore,
    _DiscoveryRetry,
    _InvocationPlanChanged,
    _InvocationUnsupported,
    _RecoveryWindowClosed,
    _file_identity,
    turn_refusal,
)
from .service_hosted_tools import (
    _ExecutorAttempt,
    _HostedUpstreamCall,
    _ModelHubHostedToolsMixin,
    _cost_payload,
    _executor_failure,
)
from .service_usage_probe import (
    ENGINE_DOWNLOAD_FAILED,
    ENGINE_INSTALL_ALREADY_RUNNING,
    UserTestCall,
    _ACCOUNT_QUOTA_WINDOWS,
    _is_disk_full_error,
    _ModelHubUsageAndProbeMixin,
    _QUOTA_PAUSE_REASONS,
    _background_discovery_period,
    _call_usage,
    _paused_for_quota,
    _project_opencode_public_models,
    _quota_used_up,
    _runtime_payload,
    ensure_runtime_dependency,
    load_opencode_public_models,
    project_opencode_public_model,
    runtime_dependency_payload,
)

CONTRACT_VERSION = 23


def seeded_source_name(vendor: str, base_url: str | None = None) -> str:
    """The name a newly created Source of ``vendor`` starts life with.

    One owner for both create paths. A vendor id is a routing key, not a name,
    so the shipped catalog's label is the seed wherever it lists the vendor —
    otherwise a subscription reads as ``xai`` beside an api-key Source of the
    same vendor reading ``xAI``. A vendor the catalog does not list (``custom``)
    is named by the host it was given, ``api.example.com``, since two relays
    both called ``custom`` cannot be told apart; without one, the id is the
    only name that channel has. The user owns the field from here on; this is
    the seed, not the display rule.
    """
    label = catalog_api_key_vendor_label(vendor)
    if label:
        return label
    host = _base_url_host(base_url)
    return host if host and _storable_source_name(host) else vendor


def _base_url_host(base_url: str | None) -> str | None:
    """``host[:port]`` of a validated base URL, without a scheme-default port."""
    if not base_url:
        return None
    try:
        parts = urlsplit(base_url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    default_port = {"http": 80, "https": 443}.get(parts.scheme.lower())
    return f"{host}:{port}" if port is not None and port != default_port else host


def _storable_backend_model_metadata(
    display_name: object,
    reasoning_efforts: object,
) -> tuple[Optional[str], list[str]]:
    proposed_display_name = normalize_storable_backend_model_text(
        display_name,
        field_name="display_name",
    )
    proposed_efforts: list[str] = []
    if isinstance(reasoning_efforts, (list, tuple)):
        for effort in reasoning_efforts:
            proposed = normalize_storable_backend_model_text(
                effort,
                field_name="reasoning_efforts",
            )
            if proposed is not None and proposed not in proposed_efforts:
                proposed_efforts.append(proposed)
    return proposed_display_name, proposed_efforts


def _cached_models_dev_catalog() -> Mapping[str, Any]:
    from vibe.models_dev_catalog import load_models_dev_catalog_with_date

    return load_models_dev_catalog_with_date(projected=True)[0]


def _with_text_only_models(
    bindings: list[SourceBinding],
) -> list[SourceBinding]:
    """Mark each bound model that its upstream's own models.dev entry declares text-only.

    Only an ``openai_chat`` Source on its vendor's official endpoint has such
    an entry: the vendor's mapped provider describes what that endpoint
    accepts. Read at sync rather than in ``_bindings``: the cached copy
    changes on its own, and a mutation compares the bindings it builds before
    and after itself. The sync never fetches, and an unreadable copy leaves
    every model undeclared, which is the engine's default.
    """

    from vibe.model_hub_runtime.api_key_vendors import official_models_dev_provider
    from vibe.models_dev_catalog import cached_models_dev_catalog, text_only_model_ids

    try:
        providers = {
            binding.source_id: official_models_dev_provider(binding.vendor, binding.base_url)
            for binding in bindings
            if binding.protocol == "openai_chat"
        }
        model_ids: dict[str, list[str]] = {}
        for binding in bindings:
            provider = providers.get(binding.source_id)
            if provider is not None:
                model_ids.setdefault(provider, []).extend((*binding.model_ids, *binding.route_model_ids))
        if not model_ids:
            return bindings
        catalog = cached_models_dev_catalog(projected=True)
        text_only = {
            provider: text_only_model_ids(provider, ids, catalog) for provider, ids in model_ids.items()
        }
    except Exception as exc:  # noqa: BLE001 - optional metadata never fails a sync
        logger.info("Model Hub engine models have no models.dev modalities: %s", type(exc).__name__)
        return bindings
    return [
        replace(
            binding,
            text_only_model_ids=tuple(
                model
                for model in dict.fromkeys((*binding.model_ids, *binding.route_model_ids))
                if model in text_only.get(providers.get(binding.source_id) or "", ())
            ),
        )
        for binding in bindings
    ]


_MODELS_DEV_CANDIDATE_FIELDS = (
    "models_dev_id",
    "context_window",
    "max_output_tokens",
    "input_modalities",
    "output_modalities",
    "supports_tools",
    "supports_reasoning",
)


def _described_as_fit_for_agent_turns(match: Mapping[str, Any]) -> bool:
    """models.dev says the model takes text and tool calls and answers in text: the least an Agent's turn needs."""

    return (
        match.get("supports_tools") is True
        and "text" in (match.get("input_modalities") or ())
        and "text" in (match.get("output_modalities") or ())
    )


def _first_party_agent_model(match: Mapping[str, Any]) -> bool:
    return (
        match.get("match_kind") == "exact"
        and match.get("first_party") is True
        and _described_as_fit_for_agent_turns(match)
    )


def _described_as_unfit_for_agent_turns(match: Mapping[str, Any]) -> bool:
    """models.dev says the model takes no tool calls, or takes or answers in something other than text."""

    if match.get("supports_tools") is False:
        return True
    return any(
        bool(modalities) and "text" not in modalities
        for modalities in (match.get("input_modalities") or (), match.get("output_modalities") or ())
    )


AGENT_CHAIN_CONTRACT_VERSION = 23
PROBE_RESULT_CONTRACT_VERSION = 23
_SOURCE_DISCOVERY_TIMEOUT_SECONDS = 15
# How long a Source that said it does not serve a model is asked for that model after the others.
_UNOFFERED_SECONDS = 300.0
_SOURCE_PROBE_TIMEOUT_SECONDS = 60
# Background inventory refresh. The first tick doubles as the startup delay, so
# a stale Source catches up shortly after boot without boot waiting on upstream.
_BACKGROUND_DISCOVERY_INTERVAL = timedelta(hours=6)
_BACKGROUND_DISCOVERY_JITTER = 0.2
_BACKGROUND_DISCOVERY_TICK = timedelta(minutes=5)
_ENDED_SIGN_IN_GRACE_S = 600
_BALANCE_TICK = timedelta(minutes=5)
_BACKGROUND_DISCOVERY_RETRY_BASE = timedelta(minutes=15)
_BACKGROUND_DISCOVERY_RETRY_CAP = timedelta(hours=6)
# A viewer of Source inventory asks for listings at most this old.
_VIEWED_DISCOVERY_AGE = timedelta(minutes=30)
# A Source marked stale is listed again once its listing is this old.
_STALE_LISTING_AGE = timedelta(minutes=15)
# A credential waiting on the user cannot list models until the user acts.
_REVOKED_DETAIL = "models.source.needs_action.credential_revoked"
_UNDISCOVERABLE_SOURCE_DETAILS = frozenset({
    "models.source.needs_action.oauth_expired",
    _REVOKED_DETAIL,
    "models.source.needs_action.account_banned",
})
_REORDER_ORDER_UNSET = object()
# Settlement generations are minted per attempt start and live only in this
# runtime's ledger, which restarts with the process. Every generation this
# runtime mints is therefore strictly greater than this pre-attempt value, and
# an attempt that started before the ledger existed settles as this value: older
# than any attempt this runtime can start, yet still able to settle a Source that
# this runtime has not attempted again.
PRE_ATTEMPT_SETTLEMENT_GENERATION = 0


logger = logging.getLogger(__name__)


def _hidden_engine_down_fields(error: BaseException) -> tuple[str, str]:
    """Class and safe code for a local failure reported to people as engine_down."""
    name = type(error).__name__
    os_detail = local_error_detail(error)
    if os_detail:
        return name, os_detail
    for attribute in ("code", "reason"):
        value = getattr(error, attribute, None)
        if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value):
            return name, value
    if name == "EngineStateError":
        message = str(error)
        if ":" not in message and re.fullmatch(r"[A-Za-z0-9 _-]{1,80}", message):
            return name, message.strip().lower().replace(" ", "_")[:64]
    return name, "unclassified"

_NATIVE_VENDOR_BACKENDS = {"anthropic": "claude", "openai": "codex"}
_FIXED_BACKEND_PROTOCOLS: dict[
    str,
    Literal["anthropic", "openai_responses", "openai_chat"],
] = {
    "claude": "anthropic",
    "codex": "openai_responses",
}


# 422: a relay that validates the body refuses a field it does not know.
_FAST_REFUSAL_STATUSES = frozenset({400, 403, 422, 429})


def _asks_fast_tier(
    catalog: FastModeCatalog | None, source: ModelHubSourceConfig, model_id: str, request: Any,
) -> bool:
    """Whether an attempt of this request on this hop carries the vendor's fast-tier field."""

    return catalog is not None and catalog.body_for(source, model_id, getattr(request, "protocol", None)) is not None


def _fast_tier_refused(outcome: Optional[RawCallOutcome]) -> bool:
    """A failed call refused before any output, as a vendor answers a fast tier it will not grant.

    The vendors give that refusal no code of its own (Anthropic answers 429
    ``rate_limit_error`` without usage credits), so any such refusal of a fast
    attempt earns one standard retry; the retry's own outcome is classified.
    """

    return (
        outcome is not None
        and not outcome.stream_started
        and outcome.http_status in _FAST_REFUSAL_STATUSES
    )


def _with_body_fields(request: Mapping[str, Any], fields: Mapping[str, Any]) -> Mapping[str, Any]:
    """The request with these top-level body fields set, its metadata kept."""

    payload = {**request, **fields}
    return request.with_payload(payload) if isinstance(request, ModelHubRequest) else payload

def _pinned_hop(request: Any, backend: str) -> tuple[str, str | None] | None:
    """The exact (Source, model) a Vibey request is pinned to (``x-avibe-pin-source``), if any."""

    return getattr(request, "pinned_hop", None) if backend == "vibey" else None


def _pin_unavailable(learned: LearnedEvidence | None = None, source_id: str = "") -> ModelHubError:
    """The pinned hop cannot serve this request before output (``vibey-hosted-tools.md`` §3.5).

    ``learned`` is the hosted feature a narrow rule just refused on that hop;
    only then does the answer carry a ``reason``.
    """

    reason = (
        {"kind": "hosted_unsupported", "tool": learned.feature.name, "aspect": learned.feature.aspect,
         "source_id": source_id}
        if learned is not None else None
    )
    return ModelHubError(PIN_UNAVAILABLE_CODE, status=409, data={"reason": reason} if reason else None)



def _sent_effort(backend: str, source: ModelHubSourceConfig, model_id: str, effort: str) -> Optional[str]:
    """The effort token ``backend`` sends a hop for the menu value ``effort``: the key its evidence is held under.

    Vibey's adapter for the hop's protocol says it (``registry.sent_effort``),
    so the menu and the wire cannot drift; the native CLIs send the value as
    the menu names it.
    """

    if backend == "vibey":
        return sent_effort(source.protocol, model_id, effort, google_subscription=source.kind == "subscription")
    return effort


def _routing_effort(request: Mapping[str, Any] | None) -> str | None:
    if request is None:
        return None
    # Vibey knows the original selection even when the vendor maps two
    # levels to the same wire token. Native clients supply their own token.
    return getattr(request, "routing_effort", None) or wire_effort(request, getattr(request, "protocol", ""))


def _google_admission_skip_reason(
    frontend_protocol: str | None,
    source_protocol: str,
    model_id: str,
    stream: bool,
    engine: str | None = None,
) -> str | None:
    """Pinned-engine facts; callers explicitly own where refusal applies."""
    if frontend_protocol != "google":
        return None
    # Pinned CPA splits the decoded action on every colon; escaping cannot
    # preserve a model colon through that parser.
    if ":" in model_id:
        return "google_model_path_unsupported"
    # Only the running binary matters. Defer this check until locked admission after cold start;
    # a staged update is not evidence that the active translator emits a terminal finishReason.
    if stream and source_protocol == "openai_responses" and engine is not None:
        try:
            if release_revision(engine) >= (8, 0, 63, 1):  # First Avibe release with CPA bdde391d53.
                return None
        except EngineManifestError:
            pass
        return "google_stream_responses_unsupported"
    return None


def _same_json_value(left: object, right: object) -> bool:
    try:
        options = {
            "allow_nan": False,
            "ensure_ascii": False,
            "separators": (",", ":"),
            "sort_keys": True,
        }
        return json.dumps(left, **options) == json.dumps(right, **options)
    except (TypeError, ValueError):
        return False


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _source_id() -> str:
    return f"src_{uuid.uuid4().hex[:12]}"


def _mask_credential(value: str) -> str:
    """Create the one-way display mask frozen by the source contract."""
    normalized = value.strip()
    if len(normalized) <= 4:
        return "…" + ("•" * len(normalized))
    prefix_length = min(7, len(normalized) - 5)
    return f"{normalized[:prefix_length]}…{normalized[-4:]}"


def search_capability_for_source(source: ModelHubSourceConfig) -> dict[str, Any] | None:
    """Return the bundled search service when this Source is search-capable."""
    return model_hub_search_service(source)


def _search_service_for_source(source: ModelHubSourceConfig) -> dict[str, Any] | None:
    return search_capability_for_source(source)


def _require_search_service_for_source(source: ModelHubSourceConfig) -> dict[str, Any]:
    """A retained Source may be readable without still supporting mutations."""
    service = _search_service_for_source(source)
    if service is None:
        raise ModelHubError("discovery_failed")
    return service


def _maintain_search_service_order(config: ModelHubConfig, source_id: str, *, add: bool) -> None:
    setting = config.hosted_tools.get("web_search")
    existing = tuple(setting.service_order or ()) if setting is not None else ()
    if add:
        if source_id in existing:
            return
        order = (*existing, source_id)
    else:
        order = tuple(item for item in existing if item != source_id)
    if setting is None:
        if not add:
            return
        setting = ModelHubHostedToolConfig()
    config.hosted_tools["web_search"] = replace(setting, service_order=order)


def _search_check_outcome(value: object) -> Literal["pass", "balance", "limit", "invalid", "unknown"]:
    if isinstance(value, SearchCredentialCheck):
        return value.outcome
    raw = getattr(value, "outcome", value)
    return raw if raw in {"pass", "balance", "limit", "invalid", "unknown"} else "unknown"


def _validated_base_url(value: object) -> Optional[str]:
    try:
        return normalize_model_hub_base_url(value)
    except (TypeError, ValueError):
        raise ModelHubError("discovery_failed") from None


def _storable_source_name(name: str) -> bool:
    return bool(name) and len(name) <= 64 and not contains_credential_material(name)


def _validated_source_name(value: object) -> str:
    """A Source name as the Web UI reads it: trimmed, present, and never a pasted credential.

    Admission owns the trim, not the config parser: a name an earlier release
    stored with edge or only whitespace must keep loading.
    """
    name = value.strip() if isinstance(value, str) else ""
    if not _storable_source_name(name):
        raise ModelHubError("discovery_failed")
    return name


def _builtin_model_ids(backend: str) -> tuple[str, ...]:
    """Built-in model ids for a fixed-menu backend, from the bundled catalog.

    What this release knew, for the agents endpoint's read-only builtin_models
    projection (agent-supply.schema.json v1.2) and as the undated guess a
    native Source starts from. Never evidence that a model does not exist.
    """
    return model_hub_fixed_menu_ids(backend)


def _native_model_ids(vendor: str) -> tuple[str, ...]:
    backend = _NATIVE_VENDOR_BACKENDS.get(vendor)
    if backend is None:
        return ()
    return _builtin_model_ids(backend)


async def _acquire_credential_ref_with_cancellation_ownership(
    service: "ModelHubService",
    operation: Awaitable[str],
    rollback_source_id: str,
    *,
    rollback_operation: RevocationOperation | None = None,
) -> str:
    """Keep ownership of an engine ref when the caller is cancelled mid-provision."""

    provision_task = asyncio.create_task(
        service._engine_call(operation)
    )
    try:
        return await asyncio.shield(provision_task)
    except asyncio.CancelledError as cancelled:
        # The shield leaves provisioning alive; wait for its ref before settling
        # cancellation so the transient material can be journaled and revoked.
        transient_ref = await await_owned_task(provision_task)
        await _rollback_credential_before_settling(
            service,
            rollback_source_id,
            transient_ref,
            operation=rollback_operation,
        )
        raise cancelled


async def _provision_transient_credential_with_cancellation_ownership(
    service: "ModelHubService",
    vendor: str,
    key: str,
    base_url: str | None,
    *, auth_scheme: str | None = None, on_reserved: Callable[[str], None] | None = None,
) -> str:
    options: dict[str, Any] = {"on_reserved": on_reserved} if on_reserved is not None else {}
    if auth_scheme is not None:
        options["auth_scheme"] = auth_scheme
    return await _acquire_credential_ref_with_cancellation_ownership(
        service,
        service.adapter.provision_transient_credential(vendor, key, base_url, **options),
        "observation",
    )


async def _rollback_credential_before_settling(
    service: "ModelHubService",
    source_id: str,
    credential_ref: str,
    *,
    operation: RevocationOperation | None = None,
) -> None:
    """Finish transient cleanup before propagating a cancellation."""

    rollback_task = asyncio.create_task(
        _require_credential_cleanup(
            service,
            source_id,
            credential_ref,
            operation=operation,
        )
    )
    try:
        await asyncio.shield(rollback_task)
    except asyncio.CancelledError as cancelled:
        await await_owned_task(rollback_task)
        raise cancelled


async def _require_credential_cleanup(
    service: "ModelHubService",
    source_id: str,
    credential_ref: str,
    *,
    operation: RevocationOperation | None = None,
) -> None:
    """Refuse to settle when cleanup is neither complete nor durable."""

    if not await service._rollback_credential(
        source_id,
        credential_ref,
        operation=operation,
    ):
        raise CredentialCleanupUnsettledError


async def _rollback_replacement_before_settling(
    service: "ModelHubService",
    source_id: str,
    replacement_ref: str,
    old_credential_ref: str | None,
    *,
    old_revocation_recorded: bool,
) -> None:
    replacement_task = asyncio.create_task(
        service._rollback_replacement(
            source_id,
            replacement_ref,
            old_credential_ref,
            old_revocation_recorded=old_revocation_recorded,
        )
    )
    try:
        await asyncio.shield(replacement_task)
    except asyncio.CancelledError as cancelled:
        await await_owned_task(replacement_task)
        raise cancelled


# Guard refusals that mean work a switch interrupted on the selected backends
# is still stopping. Every other refusal, such as a CLI running outside Avibe
# or an ordinary restart draining live work, stays the generic busy code.
_RUNTIME_STOPPING_REASONS = frozenset({"native_runtime_busy", "migration_teardown_in_progress"})


def _log_native_refusal(operation: str, error: Any) -> None:
    # The client sees only a closed busy/blocked code. Keep the credential-free
    # NativeMigrationBlockedError reason, backends and pids in the log instead.
    logger.warning(
        "%s refused: %s (backends=%s, pids=%s)",
        operation,
        error.reason,
        ",".join(error.backends),
        ",".join(str(pid) for pid in error.pids),
    )


def _binding(source: ModelHubSourceConfig) -> SourceBinding:
    if not source.credential_ref:
        raise ModelHubError("engine_down", status=503)
    source_origins = allowed_origins(source)
    if source.kind == "subscription" and not source_origins:
        raise ModelHubError("mode_switch_blocked", status=409)
    active_models = [model for model in source.models if not model.retired]
    return SourceBinding(
        source_id=source.id,
        vendor=source.vendor,
        protocol=source.protocol,
        base_url=source.base_url,
        credential_ref=source.credential_ref,
        allowed_origins=source_origins,
        model_ids=tuple(model.id for model in active_models),
        model_reasoning_efforts=tuple(
            (model.id, tuple(model.reasoning_efforts)) for model in active_models
        ),
    )


def _oauth_payload(
    flow: OAuthFlowState,
    *,
    channel: str,
    intent: Literal["create", "reauth"] = "create",
    client_nonce: str | None = None,
    expires_at_iso: str | None = None,
) -> dict:
    payload = {
        "flow_id": flow.flow_id,
        "intent": intent,
        "source_id": flow.source_id,
        "vendor": flow.vendor,
        "channel": channel,
        "state": flow.state,
        "presentation": {
            "auth_url": flow.auth_url,
            "device_code": flow.device_code,
            "expects": flow.expects,
            "instructions_key": flow.instructions_key,
        },
        "error_key": flow.error_key,
        "expires_at": (
            expires_at_iso
            if client_nonce is not None
            else flow.expires_at_iso
        ),
    }
    if client_nonce is not None:
        payload["client_nonce"] = client_nonce
    if flow.state == "failed" and flow.error_detail:
        payload["error_detail"] = flow.error_detail
    if getattr(flow, "application_failed", False) is True:
        payload["application_failed"] = True
    return payload



def _drop_discovered_models(source: ModelHubSourceConfig, model_ids: Iterable[str]) -> bool:
    """Remove these listed discovered rows; whether one was there.

    A manual row is the user's, and a retired row is the tombstone that keeps
    a model the user removed from being listed again, so both stay.
    """

    dropping = set(model_ids)
    kept = [
        model for model in source.models
        if not (model.id in dropping and model.provenance == "discovered" and not model.retired)
    ]
    dropped = len(kept) != len(source.models)
    source.models = kept
    return dropped

class ModelHubService(_ModelHubHostedToolsMixin, _ModelHubUsageAndProbeMixin):
    def __init__(
        self,
        *,
        store: ModelHubConfigStore,
        adapter: EngineAdapter,
        events: BoundedEventLog,
        provenance: Optional[BoundedProvenanceStore] = None,
        correlation: Optional[TurnCorrelationRegistry] = None,
        usage: Optional[BoundedUsageLedger] = None,
        native_oauth_adapter: Optional[NativeOAuthAdapter] = None,
        oauth_flows: Optional[OAuthFlowRegistry] = None,
        revocations: Optional[CredentialRevocationJournal] = None,
        migration_home: Optional[Path] = None,
        migration_project_roots: Callable[[], tuple[Path, ...]] | None = None,
        migration_project_names: Callable[[Collection[Path]], list[str]] | None = None,
        migration_guard: Any = None,
        migration_reconcile_auth: Callable[[dict[str, dict[str, Any]]], None] | None = None,
        migration_journal: NativeTakeoverJournal | None = None,
        requested_model_override: Optional[Callable[[BackendName], Optional[str]]] = None,
        selected_agent_override: Optional[Callable[[BackendName], Optional[str]]] = None,
        named_agents_override: Optional[
            Callable[[BackendName], list[tuple[str, Optional[str]]]]
        ] = None,
        builtin_agent_models_override: Optional[
            Callable[[], list[tuple[BackendName, str]]]
        ] = None,
        cli_present_override: Optional[Callable[[BackendName], bool]] = None,
        backend_enabled_override: Optional[Callable[[BackendName], bool]] = None,
        cli_presence_refresh: Optional[
            Callable[[bool, tuple[BackendName, ...] | None], None]
        ] = None,
        backend_catalog_changed: Optional[
            Callable[[BackendName], Awaitable[None]]
        ] = None,
        repair_model_selections: Optional[
            Callable[[frozenset[str]], Awaitable[int]]
        ] = None,
        rename_model_selections: Optional[Callable[[Mapping[str, str]], Awaitable[int]]] = None,
        now: Callable[[], datetime] = _utc_now,
        recovery: RecoveryPolicy | None = None,
        price_table: Callable[[], PriceTable] | None = None,
        models_dev_catalog: Callable[[], Mapping[str, Any]] | None = None,
        capability_evidence: CapabilityEvidenceStore | None = None,
        opaque_provenance: OpaqueProvenanceRegistry | None = None,
    ):
        self.store = store
        self.adapter = adapter
        self.events = events
        self.provenance = provenance or BoundedProvenanceStore(
            paths.get_state_dir() / "model_hub_turn_provenance.json"
        )
        self.correlation: Optional[TurnCorrelationRegistry] = correlation
        self.usage = usage or BoundedUsageLedger(
            paths.get_state_dir() / "model_hub_usage.json",
            now=now,
        )
        # One writer per ledger, shared with the gateway: both metering populations
        # then have the same owner for the lifetime of what they write.
        # Read per report: the override file is hand-edited and the catalog refreshes itself.
        self.price_table: Callable[[], PriceTable] = price_table or (
            lambda: load_price_table(paths.get_state_dir())
        )
        # Built here, at controller startup before the loop serves, so the writer's
        # first price-table read never runs on the loop and every call is tiered.
        self.usage_writer = UsageWriter(self.usage, price_table=self.price_table)
        self.native_oauth_adapter = native_oauth_adapter or UnavailableNativeOAuthAdapter()
        self.oauth_flows = oauth_flows or OAuthFlowRegistry(
            paths.get_state_dir() / "model_hub_oauth_flows.json",
            now=now,
        )
        self.revocations = revocations or CredentialRevocationJournal(
            paths.get_state_dir() / "model_hub_pending_revocations.json"
        )
        self.migration_home = migration_home
        self.migration_project_roots = migration_project_roots or (lambda: ())
        self.migration_project_names = migration_project_names or (lambda roots: [root.name or str(root) for root in roots])
        self.migration_journal = migration_journal or NativeTakeoverJournal(
            events.path.parent / "native-takeover" / "current.json"
        )
        # Beside the other state documents, so it follows wherever they live.
        self.capability_evidence = capability_evidence or CapabilityEvidenceStore(
            events.path.parent / "model_hub_capability_evidence.json"
        )
        # Opaque provider continuations are process-local by design. Unlike turn
        # provenance and capability evidence, this registry never touches disk.
        self.opaque_provenance = opaque_provenance or OpaqueProvenanceRegistry()
        # Which account refused which compacted history, by fingerprint. Forgotten, it is learned again by one refusal.
        self.refused_pasts = OpaqueProvenanceRegistry()
        # Execution identity comes from the adapter/producing admission, never
        # a packaged stamp. The static overlays below are still startup-cached.
        self.engine_stamp = UNKNOWN_ENGINE_RELEASE
        from vibe import __version__ as avibe_release

        self.avibe_release = avibe_release
        bundled_provider_overlay()
        bundled_client_presets_once()
        # A custom Source's priors read its vendors' catalog protocols (``prior_vendors``).
        api_key_vendor_catalog()
        self.migration_blocked_backends: set[str] = set()
        self.migration_guard = migration_guard or self._unavailable_migration_guard
        self.migration_reconcile_auth = migration_reconcile_auth
        self._migration_lock = asyncio.Lock()
        self._migration_task: asyncio.Task | None = None
        self._migration_item_ids: tuple[tuple[str, ...], bool] | None = None
        self.requested_model_override = requested_model_override
        self.selected_agent_override = selected_agent_override
        self.named_agents_override = named_agents_override
        # The built-in Agents' models for Vibey's starting supply; the
        # controller owns those Agent rows.
        self.builtin_agent_models_override = builtin_agent_models_override
        self.cli_present_override = cli_present_override
        # Whether the backend is switched on in Settings · Backends. The controller
        # owns that runtime fact; without it every backend reads as on.
        self.backend_enabled_override = backend_enabled_override
        self.cli_presence_refresh = cli_presence_refresh
        self.backend_catalog_changed = backend_catalog_changed
        self.repair_model_selections = repair_model_selections
        self.rename_model_selections = rename_model_selections
        self._google_ids_checked: ModelHubConfig | None = None
        self.now = now
        self.recovery = recovery or RecoveryPolicy(now=lambda: self.now())
        self.recovery.unreadable = getattr(adapter, "unreadable_credentials", frozenset)
        self.native_source_ready: Callable[[BackendName, ModelHubSourceConfig], bool] | None = None
        # Asks the CLI behind a native Source for its models; the controller, which may start that CLI, installs it.
        self.ask_source_cli: (
            Callable[[BackendName, str], Awaitable[Mapping[str, tuple[str, ...] | None]]] | None
        ) = None
        self._mutation_lock = asyncio.Lock()
        # Which (Source, model) attempts offer a vendor's fast tier; read off the
        # loop when a fast request arrives, rebuilt only when models.dev changes.
        self._fast_mode_catalog = FastModeCatalog()
        # Whether each Source and model served the last fast request fast, as its
        # response reported; the gateway records it when a fast call settles served.
        self.fast_tier_observations = FastTierObservations()
        self._oauth_start_tasks: dict[
            tuple[str, str, OAuthChannel], asyncio.Task[dict]
        ] = {}
        self._source_create_nonces: set[str] = set()
        self._search_reenable_trials: set[str] = set()
        self._search_reenable_trials_inflight: set[str] = set()
        self._search_trial_epochs: dict[str, int] = {}
        self._search_trial_identities: dict[str, tuple] = {}
        self._search_reenable_checks: dict[str, asyncio.Task] = {}
        self._service_cooldowns = ServiceCooldowns()
        # Settings › Experimental › Source filter: the owner's hook scripts around web_search and web_fetch.
        self._source_filter_hooks = SourceFilterHooks()
        set_rewrite_log_sink(SQLiteRewriteLogSink())
        # Exa's anonymous endpoint is per-IP limited; cap active MCP calls
        # without serializing a turn or the session's independent JSON-RPC ids.
        self._keyless_exa_call_semaphore = asyncio.Semaphore(
            search_service("exa-mcp", "search")["limits"]["max_concurrent"]
        )
        # Exa search/fetch share the existing IP budget; unrelated MCP hosts do not.
        self._keyless_call_semaphores = {KEYLESS_EXA_SERVICE_ID: self._keyless_exa_call_semaphore}
        self._jina_fetch_sent_at: deque[datetime] = deque()
        self._local_fetch_engine = None
        self._next_settlement_generation = PRE_ATTEMPT_SETTLEMENT_GENERATION
        self._recent_verification_skips: deque[tuple[int, str]] = deque(maxlen=128)
        self._latest_source_attempt_generation: dict[str, int] = {}
        self._model_attempts: dict[tuple[str, str], tuple[int, tuple]] = {}
        self._source_fences: dict[str, int] = {}
        # Refusals of older attempts are void: a newer one was answered, a pause was lifted, or the key is a new one.
        self._model_fences: dict[tuple[str, str], int] = {}
        self._answered_at: dict[tuple[str, str], datetime] = {}  # When a Source last answered anybody with this model.
        self._latest_manual_test: dict[str, int] = {}
        self._source_attempt_identities: dict[str, tuple | None] = {}
        self._engine_synced = False
        self._engine_preparation_failed = False
        self._engine_preparation_failure_reason: str | None = None
        self._engine_preparation_failure_cause: str | None = None
        self._searches_itself: set[str] = set()  # HostedEvidence.searches_itself
        self._engine_was_ready = False  # Once in this process. Sources can be synced before any engine is here.
        self._first_engine_task: asyncio.Task[None] | None = None
        # An engine that was given up: who waits for it, and the one loop that tries it for them all.
        self._engine_waiters = 0
        self._engine_again_task: asyncio.Task[None] | None = None
        self._engine_next_try: Any = None
        self._engine_asked = False  # By a message that has just come.
        self._engine_tried: float | None = None
        self.only_waits_for_the_engine: Callable[[], bool] = lambda: True  # Of all the work in this Avibe.
        self._first_engine_has_no_room = False
        self._runtime_install_reconcile_lock = asyncio.Lock()
        self._runtime_install_reconciled = False
        self._runtime_lifecycle_lock = asyncio.Lock()
        self._runtime_resume_task: asyncio.Task[bool | None] | None = None
        self._startup_wait_deadline: float | None = None
        self._startup_wait_stopped = asyncio.Event()
        self._runtime_resume_authorized = False
        self._runtime_resume_failed = False
        self._runtime_resume_deferred = False
        self._runtime_resume_retry_requested = False
        self._runtime_resume_stopped = False
        self._runtime_resume_timer: asyncio.TimerHandle | None = None
        self._takeover_task: asyncio.Task[None] | None = None
        self._absent_task: asyncio.Task[None] | None = None
        self._absent_wake = asyncio.Event()
        self._takeover_stopped = asyncio.Event()
        self._unoffered_until: dict[tuple[str, str | None], float] = {}
        self._runtime_fetch_failures = 0
        self._background_discovery_task: asyncio.Task[None] | None = None
        self._background_discovery_stop: asyncio.Event | None = None
        # Process-local schedule state: an unchanged listing persists nothing,
        # and a restart rediscovers stale Sources one tick after startup.
        self._background_discovery_checked: dict[str, datetime] = {}
        self.on_verified_route_inference: Callable[[str, str, datetime], Awaitable[None]] | None = None
        self.on_source_recovered: Callable[[str, str], Awaitable[None]] | None = None  # The Source and its model.
        self._background_discovery_retries: dict[str, _DiscoveryRetry] = {}
        self._background_discovery_caught_up = False
        self._background_discovery_inflight: set[str] = set()
        self._subscription_check: asyncio.Task[None] | None = None
        # Sign-ins the engine last reported as ended, and those the provider refused since: whose, since when, and when last.
        self._ended_reports: dict[str, tuple[ModelHubSourceConfig, SubscriptionRecovery]] = {}
        self._refused_sign_ins: dict[str, tuple[Any, float, float]] = {}
        self._viewed_discovery_task: asyncio.Task[None] | None = None
        # Per Source, the discovered rows it refused as models it does not serve,
        # filed under the identity (key, base URL, protocol) that refused them.
        self._stale_listings: dict[str, dict[tuple, frozenset[str]]] = {}
        self._builtin_snapshot_generations: dict[BackendName, str] = {}
        self._builtin_snapshot_cache: dict[BackendName, list[dict[str, Any]]] = {}
        self._pending_builtin_catalog_refresh: set[BackendName] = set()
        # Reset-card uses: the durable claim per account, and the presses being handled now.
        # Elapsed time for the wait after an unknown outcome: never the wall clock, which can be set.
        self.monotonic: Callable[[], float] = time.monotonic
        self.card_fences = CardFences(
            paths.get_state_dir() / "model_hub_card_fences", monotonic=lambda: self.monotonic()
        )
        self._card_presses: list[card_action.Press] = []
        self.quota = SubscriptionQuotaCache(
            self._fetch_subscription_quota,
            now=lambda: self.now(),
            monotonic=lambda: self.monotonic(),
            cache_path=events.path.parent / "model_hub_quota_cache.json",
        )
        self.balance = BalanceBook(
            recognize=self._recognize_relay,
            fetch=self._fetch_balance,
            now=lambda: self.now(),
            official_hosts=official_api_key_hosts,
            cache_path=events.path.parent / "model_hub_balances.json",
        )
        self._balance_task: asyncio.Task[None] | None = None
        # A cached copy only: the picker read must not wait on the network.
        self.models_dev_catalog: Callable[[], Mapping[str, Any]] = models_dev_catalog or (
            lambda: _cached_models_dev_catalog()
        )

    @staticmethod
    @asynccontextmanager
    async def _unavailable_migration_guard(backends, *, external_processes=True):
        # A stand-alone UI service cannot retire Controller-owned credentials.
        # Tests explicitly inject a fixture-only guard; production is wired by
        # the Controller's shared backend lifecycle coordinator.
        raise ModelHubError("mode_switch_blocked", status=409)
        yield  # pragma: no cover - required async context-manager shape

    @staticmethod
    def _source(config: ModelHubConfig, source_id: str) -> ModelHubSourceConfig:
        source = next((item for item in config.sources if item.id == source_id), None)
        if source is None:
            raise ModelHubError("source_not_found", status=404)
        return source

    @staticmethod
    def _evidence_sources(config: ModelHubConfig) -> list[ModelHubSourceConfig]:
        """Config Sources plus the stable synthetic identity for evidence joins."""

        return [*config.sources, *model_hub_builtin_sources()]

    @staticmethod
    def _agent(config: ModelHubConfig, backend: str) -> ModelHubAgentSupplyConfig:
        agent = config.agents.get(backend)
        if agent is None:
            raise ModelHubError("mode_switch_blocked")
        return agent

    def _requested_model(self, agent: ModelHubAgentSupplyConfig) -> str:
        if self.requested_model_override is not None:
            requested_model = str(
                self.requested_model_override(cast(BackendName, agent.backend)) or ""
            ).strip()
            if requested_model:
                return self._menu_model_for_selection(agent, requested_model)
        return ""

    @staticmethod
    def _menu_model_for_selection(
        agent: ModelHubAgentSupplyConfig,
        selected: str,
    ) -> str:
        """Name the menu row an Agent's model selection runs on in Gateway mode.

        Only OpenCode spells a Direct selection differently from its Gateway
        menu id; the turn path applies the same rule to its overlay snapshot.
        Direct mode runs the selection as it is spelled.
        """

        if agent.backend != "opencode" or agent.mode != "hub":
            return selected
        return opencode_menu_model_id(selected, {model.id for model in agent.models})

    def _agent_model_ids(
        self,
        agent: ModelHubAgentSupplyConfig,
        requested_model: str,
    ) -> list[str]:
        primary = (
            [model.id for model in agent.models]
        )
        seen: set[str] = set()
        model_ids: list[str] = []
        overrides = [model_id for model_id, route in agent.routes.items() if normalized_model_hub_override(route) is not None]
        for model_id in [*primary, requested_model, *overrides]:
            if model_id and model_id not in seen:
                seen.add(model_id)
                model_ids.append(model_id)
        return model_ids

    async def _read_native_ready(
        self, backend: BackendName, source: ModelHubSourceConfig, *, required: bool = False,
    ) -> bool:
        # One check spans Avibe config, PATH and the native CLI home. Charge one
        # slot per CLI, not a guessed folder. A late worker only returns a bool.
        check = self.native_source_ready
        if check is None:
            return True
        try:
            return await read_folder(
                None, lambda: check(backend, source), opaque_key=(ModelHubService._read_native_ready, backend),
            )
        except FolderTimeout:
            if required:
                # Unknown readiness must not select a different supplier or authorize an edit.
                raise ModelHubError("mapping_target_unavailable", status=409) from None
            return False

    async def _read_unavailable_native_sources(
        self, config: ModelHubConfig, backend: str | None = None, *,
        required: bool = False, reporting_reauth: bool = False,
    ) -> frozenset[str]:
        """Read only eligible native Sources. A guard or the Agents list covers both CLIs."""
        unavailable = set()
        for source in config.sources:
            if source.supply_channel != "native_cli":
                continue
            name = cast(BackendName, _NATIVE_VENDOR_BACKENDS.get(source.vendor))
            if not name or (backend is not None and name != backend) or not source_eligible_for_backend(source, name):
                continue
            # Lists and guards never use Direct supply. A single-backend gateway
            # request, however, may still serve a turn admitted before a switch.
            if backend is None and config.agents[name].mode != "hub":
                continue
            recovered = source_after_cooldown_recovery(source, self.now())
            try:
                ready = await self._read_native_ready(name, recovered, required=required)
            except Exception as error:
                if not reporting_reauth:
                    raise
                # An unreadable CLI affects supply, not an already confirmed login.
                # Never include a path or credential from the reader's diagnostics.
                logger.warning("Native readiness unavailable during reauth for %s (%s)", name, type(error).__name__)
                ready = False
            if not ready:
                unavailable.add(source.id)
        return frozenset(unavailable)

    def _unavailable_native_sources(
        self,
        config: ModelHubConfig,
        backend: BackendName,
    ) -> frozenset[str]:
        if self.native_source_ready is None:
            return frozenset()
        return frozenset(
            source.id
            for source in config.sources
            if source.supply_channel == "native_cli"
            and source_eligible_for_backend(source, backend)
            and not self.native_source_ready(
                backend,
                source_after_cooldown_recovery(source, self.now()),
            )
        )

    @staticmethod
    def _existing_native_source(
        config: ModelHubConfig,
        vendor: str,
    ) -> ModelHubSourceConfig | None:
        backend = _NATIVE_VENDOR_BACKENDS.get(vendor)
        if backend is None:
            return None
        return next(
            (
                source
                for source in config.sources
                if source.supply_channel == "native_cli"
                and source_eligible_for_backend(source, cast(BackendName, backend))
            ),
            None,
        )

    async def _settle_pending_native_creates(self, vendor: str) -> None:
        """Keep the native slot claimed until a finished create is committed.

        The CLI login releases its credential lease as soon as it finishes, but
        its Source is committed only by a later status read. In between, the
        slot looks empty to both the singleton check and CLI custody, so another
        start would be admitted and overwrite the credential that login just
        wrote. Commit a finished create first, so the singleton check sees it,
        and refuse while one is still in progress.
        """

        for flow_id, binding in self.oauth_flows.pending_creates(vendor, "native_cli"):
            try:
                flow = await self._oauth_status(flow_id, "native_cli")
                self._raise_if_flow_expired(flow_id, flow)
            except ModelHubError as error:
                # Both reads forget a flow that can no longer finish.
                if error.code in {"flow_not_found", "flow_expired"}:
                    continue
                raise
            if flow.state == "success":
                await self._materialize_completed_oauth(flow_id, binding, flow)
            elif flow.state not in {"failed", "cancelled"}:
                raise ModelHubError(
                    "native_login_in_progress",
                    status=409,
                    detail="modelHub.errors.native_login_in_progress",
                )

    @staticmethod
    def _credential_storage_failure(error: Exception) -> ModelHubError:
        """Name a key that could not be sealed without blaming the engine."""
        reason = getattr(error, "reason", None)
        if reason == "avault_authorization_required":
            return ModelHubError(
                "avault_authorization_required", status=503,
                detail="modelHub.errors.avault_authorization_required",
            )
        if reason == "outside_gui_session":
            return ModelHubError(
                "outside_gui_session", status=503,
                detail="modelHub.errors.outside_gui_session",
            )
        if reason == "stale_login_session":
            return ModelHubError(
                "stale_login_session", status=503,
                detail="modelHub.errors.stale_login_session",
            )
        if reason == "keychain_storage_unavailable":
            return ModelHubError(
                "credential_storage_unavailable", status=503,
                detail="modelHub.errors.credential_storage_keychain",
            )
        if reason == "credential_unreadable":
            return ModelHubError(
                "credential_storage_unavailable", status=503,
                detail="modelHub.errors.credential_storage_unreadable",
            )
        return ModelHubError(
            "credential_storage_unavailable", status=503,
            detail="modelHub.errors.credential_storage_unavailable",
        )

    async def _engine_call(self, awaitable):
        try:
            return await awaitable
        except OriginNotAllowedError:
            raise ModelHubError("mode_switch_blocked", status=409) from None
        except ModelDiscoveryError as exc:
            raise ModelHubError(
                "discovery_failed",
                status=502,
                detail="modelHub.errors.authentication_failed" if exc.rejected_status is not None else None,
                data={
                    **({"upstream_status": exc.upstream_status} if exc.upstream_status is not None else {}),
                    **({"upstream_detail": exc.upstream_detail} if exc.upstream_detail else {}),
                },
            ) from None
        except RuntimePlatformUnsupportedError:
            raise ModelHubError("runtime_platform_unsupported", status=422) from None
        except EngineUnavailableError as exc:
            code = "engine_withdrawn" if getattr(exc, "reason", None) == "engine_withdrawn" else "engine_down"
            raise ModelHubError(code, status=503, local_error_detail=local_error_detail(exc)) from None
        except NativeOAuthUnavailableError:
            raise ModelHubError("engine_down", status=503) from None
        except ModelHubError:
            raise
        except Exception as exc:
            from vibe.model_hub_runtime.state import EngineCredentialStorageError

            if isinstance(exc, EngineCredentialStorageError):
                raise self._credential_storage_failure(exc) from None
            # Engine failures may carry upstream context. Never expose or log it.
            failure_class, failure_code = _hidden_engine_down_fields(exc)
            logger.warning(
                "Model Hub local failure reported as engine_down: class=%s code=%s",
                failure_class, failure_code,
            )
            raise ModelHubError("engine_down", status=503, local_error_detail=local_error_detail(exc)) from None

    async def _oauth_call(self, awaitable, *, flow_id: Optional[str] = None):
        try:
            return await awaitable
        except KeyError:
            if flow_id is not None:
                self.oauth_flows.forget(flow_id)
            raise ModelHubError("flow_not_found", status=404) from None
        except EngineUnavailableError as exc:
            code = "engine_withdrawn" if getattr(exc, "reason", None) == "engine_withdrawn" else "engine_down"
            raise ModelHubError(code, status=503) from None
        except NativeOAuthUnavailableError:
            raise ModelHubError("engine_down", status=503) from None
        except BackendLoginInProgressError as error:
            raise ModelHubError(
                error.code,
                status=409,
                detail="modelHub.errors.native_login_in_progress",
            ) from None
        except OAuthSubmissionRejectedError as error:
            raise ModelHubError(
                "submission_rejected",
                status=422,
                detail=(
                    "modelHub.errors.submission_rejected_other_attempt"
                    if error.reason == "other_attempt"
                    else None
                ),
            ) from None
        except ModelHubError:
            raise
        except Exception as error:
            from vibe.model_hub_runtime.state import EngineCredentialStorageError

            if isinstance(error, EngineCredentialStorageError):
                raise self._credential_storage_failure(error) from None
            from core.backend_restart import NativeMigrationBlockedError

            # A native writer refusal is an answered state, not an engine
            # outage: reporting it as engine_down sends the user retrying a
            # start that the same refusal will block again.
            if isinstance(error, NativeMigrationBlockedError):
                code = (
                    error.reason
                    if error.reason in {"config_recovery", "migration_recovery_pending"}
                    else "migration_native_busy"
                )
                raise ModelHubError(code, status=409) from None
            failure_class, failure_code = _hidden_engine_down_fields(error)
            logger.warning(
                "Model Hub OAuth operation failed locally and is reported as engine_down: class=%s code=%s",
                failure_class, failure_code,
            )
            raise ModelHubError("engine_down", status=503) from None

    def _bindings(self, config: ModelHubConfig) -> list[SourceBinding]:
        route_targets: dict[str, set[str]] = {}
        sources = {source.id: source for source in config.sources}
        for backend, agent in config.agents.items():
            for model_id in self._agent_model_ids(agent, ""):
                for hop in effective_model_route(config, cast(BackendName, backend), model_id).hops:
                    source = sources.get(hop.source_id)
                    if source is not None and source_supports_passthrough(source) and not source_model_retired(source, hop.model_id):
                        route_targets.setdefault(source.id, set()).add(hop.model_id)
        return [
            replace(
                _binding(source),
                route_model_ids=tuple(sorted(route_targets.get(source.id, ()))),
                retained_image_model_ids=(
                    retained_image_model_ids(source, self.capability_evidence) if config.enabled else ()
                ),
            )
            for source in config.sources
            if source.supply_channel == "hub"
            and (source_supports_passthrough(source) or any(not model.retired for model in source.models))
        ]

    @staticmethod
    def _clone_config(config: ModelHubConfig) -> ModelHubConfig:
        return config.revalidated()

    @staticmethod
    def _replace_source(config: ModelHubConfig, source: ModelHubSourceConfig) -> ModelHubConfig:
        """Copy the edited Source's path, not any of the unchanged model inventories."""

        updated = replace(config, sources=[source if item.id == source.id else item for item in config.sources])
        updated.vibey_supply_pending = config.vibey_supply_pending
        return updated

    @staticmethod
    def _persisted_credential(
        config: ModelHubConfig,
        source_id: str,
        credential_ref: str | None,
    ) -> bool:
        if credential_ref is None:
            return False
        return any(
            source.id == source_id and source.credential_ref == credential_ref
            for source in config.sources
        )

    def _reconcile_native_auth(self, backends: tuple[str, ...]) -> None:
        """Mirror the actual persisted direction while takeover still owns admission."""
        reader = getattr(self.store, "native_auth_snapshot", None)
        snapshot = reader(backends) if callable(reader) else {}
        if self.migration_reconcile_auth is not None:
            self.migration_reconcile_auth(snapshot)

    async def _save_config(
        self, config: ModelHubConfig, *, fence_test: str | None = None, expected: ModelHubConfig | None = None,
    ) -> ModelHubConfig:
        """Persist the Model Hub section; the one door every config write goes through.

        The file work (the migration journal check, the cross-process config
        lock, the rewrite of the whole config file) runs on a worker thread, so
        the controller loop never waits on another process's lock or a slow
        disk. Callers hold ``_mutation_lock`` from the load they changed to this
        save, so writes stay serialized. The recovery reconcile and its waiters'
        wake-up are loop state and stay on the loop.
        """

        def publish(canonical: ModelHubConfig) -> ModelHubConfig:
            if fence_test is not None:
                self._latest_manual_test.pop(fence_test, None)
            return self._publish_saved(canonical)

        worker = asyncio.create_task(asyncio.to_thread(self._persist_config, config, expected))
        try:
            canonical = await asyncio.shield(worker)
        except asyncio.CancelledError as cancelled:
            # The write is underway in its thread and will land. Hold the caller, and the mutation lock it holds,
            # until it has, and publish it: otherwise a later write could start from the older snapshot and be
            # overwritten when this one finishes.
            try:
                canonical = await await_owned_task(worker)
            except BaseException:
                raise cancelled from None
            publish(canonical)
            raise cancelled
        return publish(canonical)

    def _publish_saved(self, canonical: ModelHubConfig) -> ModelHubConfig:
        """The loop-side half of a save: recovery follows the saved Sources and its waiters wake."""

        self.recovery.reconcile(canonical)
        self.recovery.notify()
        self._service_cooldowns.reconcile(canonical)
        live = {source.id: source_identity(source) for source in canonical.sources}
        for sid, identity in tuple(self._search_trial_identities.items()):
            if live.get(sid) != identity:
                self._drop_search_reenable_trial(sid)
        return canonical

    def _permitted_takeover(self, canonical: ModelHubConfig) -> dict | None:
        """Check the persisted takeover decision before committing either store."""
        try:
            pending = self.migration_journal.load()
        except (TakeoverStateError, OSError):
            raise ModelHubError("migration_item_conflict", status=409) from None
        reverse = pending is not None and pending["phase"] == "reverting"
        if pending is not None and canonical.to_payload() not in (
            (pending["previous"],) if reverse else (
                pending["updated"], (pending.get("terminal") or {}).get("config"),
            )
        ):
            # The write-ahead decision must not overwrite intervening route
            # edits on recovery. Finish/revert that decision before new writes.
            raise ModelHubError("migration_item_conflict", status=409)
        return pending

    def _persist_config(self, config: ModelHubConfig, expected: ModelHubConfig | None = None) -> ModelHubConfig:
        """``_save_config``'s blocking half, run off the loop: canonicalize and write."""
        canonical = config.revalidated()
        pending = self._permitted_takeover(canonical)
        reverse = pending is not None and pending["phase"] == "reverting"
        if pending is not None and isinstance(self.store, V2ModelHubConfigStore):
            native_before = pending.get("native_before", {})
            self.store.save_takeover(
                canonical,
                pending.get("native_after", {}) if reverse else native_before,
                native_before if reverse else pending.get("native_after", {}),
                expected_hub=tuple(value for value in (
                    pending["previous"], pending["updated"],
                    (pending.get("terminal") or {}).get("config"),
                ) if value is not None),
            )
        elif expected is not None and isinstance(self.store, V2ModelHubConfigStore):
            from config.v2_config import config_file_lock

            with config_file_lock():
                if self.store.load() != expected:
                    raise ModelHubError("config_recovery", status=409)
                self.store.save(canonical)
        else:
            self.store.save(canonical)
        return canonical

    async def _save_projection_neutral(
        self,
        previous: ModelHubConfig,
        updated: ModelHubConfig,
    ) -> ModelHubConfig:
        """Persist a synchronous mutation proven not to affect engine bindings."""

        if self._bindings(previous) != self._bindings(updated):
            raise AssertionError("projection-neutral mutation changed engine bindings")
        # A settings writer can commit even while the controller holds its own lock.
        renewal = any(a.subscription_times != b.subscription_times for a, b in zip(previous.sources, updated.sources))
        return await self._save_config(updated, expected=previous if renewal else None)

    def _save_projection_neutral_blocking(self, previous: ModelHubConfig, updated: ModelHubConfig) -> ModelHubConfig:
        """``_save_projection_neutral`` for a synchronous hook; it blocks the loop for the write.

        Only native reauth's irreversible-start hook uses it: that hook's contract (``AgentAuthService``'s
        ``on_irreversible_start``) is synchronous, and it writes once per user-started reauth. Everything else
        saves through ``_save_config``.
        """

        if self._bindings(previous) != self._bindings(updated):
            raise AssertionError("projection-neutral mutation changed engine bindings")
        return self._publish_saved(self._persist_config(updated))

    async def _save_runtime_config(
        self,
        previous: ModelHubConfig,
        updated: ModelHubConfig,
    ) -> bool:
        """Best-effort persistence for runtime state during config recovery."""

        try:
            await self._save_projection_neutral(previous, updated)
        except ValueError as exc:
            if "recovery warnings" not in str(exc):
                raise
            logger.warning("Skipped Model Hub runtime-state persistence during config recovery")
            return False
        return True

    def _mint_settlement_generation(self) -> int:
        self._next_settlement_generation += 1
        return self._next_settlement_generation

    def _reserve_settlement_generation(
        self, source_id: str, *, source: ModelHubSourceConfig | None = None, model_id: str | None = None,
    ) -> int:
        """Reserve on the loop; an already-admitted snapshot avoids a second config read."""
        generation = self._mint_settlement_generation()
        self._latest_source_attempt_generation[source_id] = generation
        if source is None:
            source = next((item for item in self.store.load().sources if item.id == source_id), None)
        if source is not None:
            self._source_attempt_identities[source_id] = source_identity(source)
            if model_id is not None:
                before = self._model_attempts.get((source_id, model_id))
                if before is not None and before[1] != source_identity(source):
                    self._model_fences[source_id, model_id] = generation
                self._model_attempts[source_id, model_id] = generation, source_identity(source)
        return generation

    def _fence_source_attempts(self, source: ModelHubSourceConfig, generation: int) -> None:
        self._source_attempt_identities[source.id] = source_identity(source)
        self._latest_source_attempt_generation[source.id] = generation
        self._source_fences[source.id] = generation

    def _settlement_current(self, source: ModelHubSourceConfig, generation: int | None, model_id: str | None = None) -> bool:
        return self._settlement_rejection(source, generation, model_id) is None

    def _settlement_rejection(
        self, source: ModelHubSourceConfig, generation: int | None, model_id: str | None,
    ) -> str | None:
        if generation is None:
            return "generation_missing"
        if generation < self._source_fences.get(source.id, generation):
            return "stale_generation"
        # A newer sibling request cannot supersede this model. Keep the Source ledger
        # for tool-only services, manual Tests and pre-restart native observations.
        if model_id is not None and (attempt := self._model_attempts.get((source.id, model_id))) is not None:
            if generation != attempt[0]:
                return "stale_generation"
            identity = attempt[1]
        else:
            if generation < self._latest_source_attempt_generation.get(source.id, generation):
                return "stale_generation"
            identity = self._source_attempt_identities.get(source.id, source_identity(source))
        return None if identity == source_identity(source) else "source_changed"

    def _refusal_counts(self, source: ModelHubSourceConfig, generation: int, model_id: str) -> bool:
        """Whether an attempt may put its Source to rest although a newer one is out.

        A newer attempt outranks it by its answer, not by being sent. Dropped, the older refusal leaves no rest, so its
        chat asks again at once and is the newest itself: two chats whose refusals cross would go on like that.
        """
        attempt = self._model_attempts.get((source.id, model_id))
        return (
            source.supply_channel == "hub"  # Nobody here asks again for a program on its own sign-in.
            and attempt is not None and attempt[1] == source_identity(source)
            and generation >= self._source_fences.get(source.id, generation)
            and generation >= self._model_fences.get((source.id, model_id), generation)
            # Whoever tries it at the end of a rest, or asks for a person, is about to say how it stands.
            and not self.recovery.on_trial(source.id, model_id)
        )

    def recovery_annotations(self, config: ModelHubConfig) -> dict[tuple[str, str | None], SourceRecoveryAnnotation]:
        """Read live health once; preview/guard drafts cannot mutate its owner."""

        current = self.store.load()
        annotations = self.recovery.annotations(current)
        identities = {source.id: source_identity(source) for source in current.sources}
        matching = {source.id for source in config.sources if identities.get(source.id) == source_identity(source)}
        return {key: value for key, value in annotations.items() if key[0] in matching}

    def _ensure_config_writable(self) -> None:
        ensure_writable = getattr(self.store, "ensure_writable", None)
        if callable(ensure_writable):
            ensure_writable()

    def _claim_source_create_nonce_locked(self, client_nonce: str) -> None:
        if any(
            source.client_nonce == client_nonce
            for source in self.store.load().sources
        ):
            raise ModelHubError("source_nonce_conflict", status=409)
        if client_nonce in self._source_create_nonces:
            raise ModelHubError("source_create_in_progress", status=409)
        self._source_create_nonces.add(client_nonce)

    async def _credential_addresses(self, config: ModelHubConfig) -> dict[str, str]:
        """Only the engine can prove which address belongs to which Source."""
        addresses: dict[str, str] = {}
        for source in config.sources:
            if not source.credential_ref:
                continue
            try:
                address = await self.adapter.credential_address(source.credential_ref)
            except Exception:
                logger.debug("model hub: no provable address for source %s", source.id)
                continue
            if address:
                addresses[source.id] = address
        return addresses

    async def repair_google_model_prefixes(self) -> None:
        """At startup only the protocol proof is available; don't demand the engine."""
        await self._repair_stored_model_ids(startup=True)

    async def _repair_stored_model_ids(self, *, startup: bool = False) -> bool:
        """One snapshot and one commit for all the model id joins.

        On demand unwrap proven credential addresses first: the id underneath
        can itself be a legacy Google resource name. SQLite must follow that
        same order before we clear the config witness. A failed write leaves
        the whole pass retryable; both selection transforms are idempotent.
        """
        async with self._mutation_lock:
            config = self.store.load()
            payload = config.to_payload()
            config.restore_route_hops(payload)
            addresses: dict[str, str] = {}
            credential = AddressRepair(payload)
            if not startup and payload_carries_credential_address(payload):
                addresses = await self._credential_addresses(config)
                credential = repair_credential_addresses(payload, addresses)
            google = AddressRepair(credential.payload)
            renames: dict[str, str] = {}
            # Store snapshots are immutable until a save or external reload.
            if (credential.changed or config is not self._google_ids_checked) and payload_carries_google_model_prefix(
                credential.payload
            ):
                google, renames = repair_google_model_prefixes(credential.payload)
            if not credential.changed and not google.changed:
                self._google_ids_checked = config
                return False
            if renames and self.rename_model_selections is None:
                # A reader without the SQLite owner must not clear its witness.
                return False
            try:
                updated = ModelHubConfig.from_payload(google.payload, _repaired_from=config)
                # Reject recovery and takeover conflicts before either store moves.
                await asyncio.to_thread(self._ensure_config_writable)
                await asyncio.to_thread(self._permitted_takeover, updated)
                selections = 0
                if credential.changed:
                    selections += await self._repair_selections(frozenset(addresses.values()))
                if renames and self.rename_model_selections is not None:
                    selections += await self.rename_model_selections(renames)
                # A projection failure must never roll config back over SQLite.
                # Leave the engine dirty for the demand's ordinary sync below;
                # at startup that deliberately waits until the first demand.
                await self._commit_synced(config, updated, defer_sync=True)
            except Exception:
                logger.warning("model hub: could not repair stored model ids", exc_info=True)
                return False
        logger.info(
            "model hub: repaired stored ids (%d source models, %d route hops, %d routes, "
            "%d agent menu entries, %d model selections)",
            credential.models + google.models, credential.hops + google.hops,
            credential.routes + google.routes, credential.menu_entries + google.menu_entries, selections,
        )
        if not startup:
            backends = dict.fromkeys((*credential.backends, *google.backends))
            await self._refresh_repaired_catalogs(tuple(backends))
        return True

    async def _refresh_repaired_catalogs(self, backends: tuple[str, ...]) -> None:
        # A running backend answers from the catalog it was started with, so
        # reconciling the engine leaves it offering the ids that were just
        # renamed. Same follow-up any other catalog mutation makes.
        for backend in backends:
            try:
                await self._refresh_backend_catalog(cast(BackendName, backend))
            except Exception:
                logger.warning(
                    "model hub: could not refresh %s after an address repair",
                    backend,
                    exc_info=True,
                )

    async def _repair_selections(self, addresses: frozenset[str]) -> int:
        """Hand the proven addresses to the owner of persisted selections."""

        if self.repair_model_selections is None or not addresses:
            return 0
        return await self.repair_model_selections(addresses)

    async def _sync_sources(self, config: ModelHubConfig, *, force_empty: bool = False) -> None:
        bindings = self._bindings(config)
        has_hub_sources = any(
            source.supply_channel == "hub" for source in config.sources
        )
        # Empty is an intentional projection on downgrade. sync_sources replaces
        # bindings, not credential files; never leave a stale last Source bound.
        if not bindings and not force_empty and not has_hub_sources and not config.set_aside_sources:
            self._engine_preparation_failed = False
            self._engine_preparation_failure_reason = None
            self._engine_preparation_failure_cause = None
            return
        # Reading the catalog copy takes tens of milliseconds; keep it off the loop.
        bindings = await asyncio.to_thread(_with_text_only_models, bindings)
        await self._engine_call(self.adapter.sync_sources(bindings))
        self._engine_preparation_failed = False
        self._engine_preparation_failure_reason = None
        self._engine_preparation_failure_cause = None

    async def _commit_synced(
        self,
        previous: ModelHubConfig,
        updated: ModelHubConfig,
        *,
        rollback_on_sync_failure: bool = True,
        defer_sync: bool = False,
        fence_test: str | None = None,
    ) -> None:
        """Persist the authoritative config and reconcile bindings now or on the next demand.

        A cross-store repair defers projection: the config can't roll back
        independently of selections, and startup must not start the engine.
        """

        updated = updated.revalidated()
        previous_bindings = self._bindings(previous)
        updated_bindings = self._bindings(updated)
        # SourceBinding order is the engine-config serialization order. Agent
        # Route target order is not part of this projection, so a pure chain reorder
        # compares equal and does not touch the engine.
        changed = previous_bindings != updated_bindings
        if changed:
            self._engine_synced = False
        await self._save_config(updated, fence_test=fence_test)
        if not changed or defer_sync:
            return
        try:
            await self._sync_sources(updated, force_empty=bool(previous_bindings))
        except asyncio.CancelledError:
            # The config write is the persistence boundary. A cancelled sync is
            # reconciled by the next demand and must not roll back a saved ref.
            self._engine_synced = False
            raise
        except Exception:
            if not rollback_on_sync_failure:
                raise
            await self._save_config(previous)
            try:
                await self._sync_sources(previous, force_empty=bool(updated_bindings))
            except ModelHubError:
                self._engine_synced = False
            else:
                self._engine_synced = True
            raise
        self._engine_synced = True

    async def _ensure_engine_synced(self) -> None:
        pending_revocations = self.revocations.list()
        if self._engine_synced and not pending_revocations:
            return
        async with self._mutation_lock:
            pending_revocations = self.revocations.list()
            if self._engine_synced and not pending_revocations:
                return
            await self._replay_credential_revocations_locked(
                self.store.load(), pending_revocations, sync_engine=True,
            )

    async def _replay_credential_revocations_locked(
        self,
        config: ModelHubConfig,
        pending_revocations: list[PendingCredentialRevocation],
        *,
        sync_engine: bool = False,
    ) -> list[PendingCredentialRevocation]:
        """Replay with shared custody guards and return remaining unowned intents."""

        takeover = self.migration_journal.load()
        takeover_credentials = {
            (credential["source_id"], credential["credential_ref"])
            for credential in (takeover or {}).get("credentials", [])
        }
        if sync_engine:
            await self._sync_sources(config, force_empty=bool(pending_revocations))
            self._engine_synced = True
        active_credentials = {
            source.id: source.credential_ref for source in config.sources
        }
        for pending in pending_revocations:
            if (pending.credential_ref in config.reserved_credential_refs
                    or active_credentials.get(pending.source_id) == pending.credential_ref):
                try:
                    self.revocations.remove(pending.source_id, pending.credential_ref)
                except OSError:
                    pass
                continue
            if (pending.source_id, pending.credential_ref) in takeover_credentials:
                # A prepared takeover owns refs before they appear in config.
                # Other consumers cannot revoke its not-yet-committed grant.
                continue
            if pending.operation == "cleanup_orphaned_oauth_material":
                try:
                    cleaned = await self.adapter.cleanup_orphaned_oauth_material(pending.credential_ref)
                except Exception:
                    continue
                if not cleaned:
                    continue
            elif pending.operation in {"revoke_api_key_credential", "revoke_search_credential"}:
                revoker = (
                    self.adapter.revoke_search_credential
                    if pending.operation == "revoke_search_credential"
                    else self.adapter.revoke_api_key_credential
                )
                try:
                    await revoker(pending.credential_ref)
                except Exception:
                    # Only successful exact-namespace cleanup establishes
                    # absence. Metadata errors are not retirement proof.
                    continue
            else:
                try:
                    await self.adapter.revoke_credential(pending.credential_ref)
                except Exception as error:
                    if not self._credential_was_already_revoked(error):
                        continue
            try:
                self.revocations.remove(pending.source_id, pending.credential_ref)
            except OSError:
                pass

        # A retained intent is not necessarily failed cleanup: active Sources
        # and prepared takeovers still own their refs. Re-read after replay so
        # callers can gate new custody on the actual unowned postcondition.
        return [
            pending for pending in self.revocations.list()
            if pending.credential_ref not in config.reserved_credential_refs
            and active_credentials.get(pending.source_id) != pending.credential_ref
            and (pending.source_id, pending.credential_ref) not in takeover_credentials
        ]

    async def _require_api_key_cleanup_locked(self, config: ModelHubConfig) -> None:
        """Refuse new search custody while prior unowned API keys await cleanup."""

        try:
            pending = [
                entry for entry in self.revocations.list()
                if entry.operation in {"revoke_api_key_credential", "revoke_search_credential"}
            ]
            if not pending:
                return
            remaining = await self._replay_credential_revocations_locked(config, pending)
        except OSError:
            raise ModelHubError("engine_down", status=503) from None
        if any(entry.operation in {"revoke_api_key_credential", "revoke_search_credential"} for entry in remaining):
            # The journal owns the old ref, so a create nonce can be released,
            # but that durable ownership does not permit another credential.
            raise ModelHubError("engine_down", status=503)

    async def _wait_for_startup(self, resume: asyncio.Task[bool | None]) -> None:
        stopped = self._startup_wait_stopped
        withdrawn = getattr(self.adapter, "withdrawn", None)
        if stopped.is_set() or (withdrawn is not None and withdrawn.is_set()) or not self.store.load().enabled:
            return
        clock = asyncio.get_running_loop().time
        start = clock()
        self._startup_wait_deadline = self._startup_wait_deadline or start + 10.0
        remaining = self._startup_wait_deadline - start
        if remaining <= 0:
            return
        interrupts = [asyncio.create_task(event.wait()) for event in (stopped, withdrawn) if event is not None]
        outcome = "stopped"
        try:
            done, _ = await asyncio.wait([resume, *interrupts], timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if stopped.is_set() or (withdrawn is not None and withdrawn.is_set()):
                raise ModelHubError("engine_down" if stopped.is_set() else "engine_withdrawn", status=503)
            if resume not in done:
                outcome = "timed_out"
            elif not resume.cancelled():
                outcome = "ready" if resume.exception() is None and resume.result() else "failed"
        finally:
            for waiter in interrupts:
                waiter.cancel()
            logger.info("Model Hub startup wait outcome=%s elapsed_ms=%d", outcome, round((clock() - start) * 1000))

    async def _prepare_engine_for_demand(self, *, already_synced: bool = False, wait_for_resume: bool = True) -> None:
        resume = self._runtime_resume_task
        if wait_for_resume and resume is not None and not resume.done() and self._runtime_resume_authorized:
            await self._wait_for_startup(resume)
        try:
            await self._ensure_runtime_dependency()
            repaired = await self._repair_stored_model_ids()
            if already_synced and not repaired:
                self._engine_preparation_failed = False
                self._engine_preparation_failure_reason = None
                self._engine_preparation_failure_cause = None
                self._engine_was_ready = True
                return
            await self._ensure_engine_synced()
        except Exception as exc:
            self._engine_preparation_failed = True
            reason = (
                exc.data.get("reason")
                if isinstance(exc, ModelHubError) and isinstance(exc.data, Mapping)
                else getattr(exc, "reason", None)
            )
            failure_cause = (
                exc.data.get("download_failure_cause")
                if isinstance(exc, ModelHubError) and isinstance(exc.data, Mapping)
                else getattr(exc, "download_failure_cause", None)
            )
            self._engine_preparation_failure_reason = reason if isinstance(reason, str) and reason else None
            self._engine_preparation_failure_cause = (
                failure_cause if failure_cause in {"offline", "disk_full", "other"} else None
            )
            raise
        if self._engine_preparation_failed:
            self.recovery.notify()  # Requests that wait for the engine go on.
        self._engine_preparation_failed = False
        self._engine_preparation_failure_reason = None
        self._engine_preparation_failure_cause = None
        self._engine_was_ready = True

    async def stop(self) -> None:
        self._startup_wait_stopped.set()
        task = self._migration_task
        if task is not None and not task.done():
            try:
                # A disconnected requester does not own the handoff lifetime.
                # Retire the runtime only once custody has settled or a durable
                # recovery record has captured the failure.
                await await_owned_task(task)
            except Exception:
                logger.warning("Native takeover remains pending during shutdown")
        self._takeover_stopped.set()
        self._absent_wake.set()
        for later in (self._takeover_task, self._absent_task):
            if later is not None and not later.done():  # Ends at once, or after the attempt it is in.
                await asyncio.gather(await_owned_task(later), return_exceptions=True)
        self._takeover_task = self._absent_task = None
        self._runtime_resume_stopped = True
        self._runtime_resume_failed = False
        self._runtime_resume_deferred = False
        self._runtime_resume_retry_requested = False
        if self._runtime_resume_timer is not None:
            self._runtime_resume_timer.cancel()
        resume, self._runtime_resume_task = self._runtime_resume_task, None
        if resume is not None and not resume.done():
            # Drain rather than cancel: the installer runs in a worker thread
            # that cancellation cannot stop, and the adapter must not stop
            # beneath it. A retired resume never starts the engine.
            await await_owned_task(resume)
        first_engine, self._first_engine_task = self._first_engine_task, None
        if first_engine is not None and not first_engine.done():
            self.recovery.notify()  # Drained like the resume: it ends after the attempt it is in.
            await asyncio.gather(await_owned_task(first_engine), return_exceptions=True)
        again, self._engine_again_task = self._engine_again_task, None
        if again is not None and not again.done():
            self.recovery.notify()
            await asyncio.gather(await_owned_task(again), return_exceptions=True)
        discovery, self._background_discovery_task = self._background_discovery_task, None
        viewed, self._viewed_discovery_task = self._viewed_discovery_task, None
        balance, self._balance_task = self._balance_task, None
        if self._background_discovery_stop is not None:
            self._background_discovery_stop.set()
        # Background listings never start the engine, and an upstream listing
        # is cancelled outright. An engine listing's worker is owned and
        # bounded, so these return only once nothing still uses the engine
        # that `adapter.stop()` retires.
        retiring = [task for task in (discovery, viewed, balance, self._subscription_check, *self._search_reenable_checks.values())
                    if task is not None and not task.done()]
        for task in retiring:
            task.cancel()
        await asyncio.gather(*retiring, return_exceptions=True)
        await self.quota.close()
        await self.balance.close()
        close_provenance = getattr(self.provenance, "close", None)
        if callable(close_provenance):
            await asyncio.to_thread(close_provenance)
        async with self._runtime_lifecycle_lock:
            await self.adapter.stop()

    @staticmethod
    def _credential_was_already_revoked(error: Exception) -> bool:
        # The frozen adapter surface has no typed not-found result. Match the
        # concrete runtime's closed error here so replay remains idempotent.
        from vibe.model_hub_runtime.state import EngineStateError

        return (
            isinstance(error, EngineStateError)
            and str(error) == "credential is unavailable"
        )

    def _oauth_adapter(self, channel: OAuthChannel) -> OAuthAdapter:
        if channel == "hub":
            return self.adapter
        return self.native_oauth_adapter

    def _oauth_channel(self, flow_id: str) -> OAuthChannel:
        return self._oauth_binding(flow_id).channel

    @staticmethod
    def _is_hub_unsuccessful_terminal(
        binding: OAuthFlowBinding,
        flow: OAuthFlowState,
    ) -> bool:
        return (
            binding.channel == "hub"
            and flow.state in {"failed", "cancelled"}
        )

    def _oauth_binding(self, flow_id: str) -> OAuthFlowBinding:
        binding = self.oauth_flows.binding(flow_id)
        if binding is None:
            raise ModelHubError("flow_not_found", status=404)
        return binding

    async def _oauth_status(self, flow_id: str, channel: OAuthChannel) -> OAuthFlowState:
        return await self._oauth_call(
            self._oauth_adapter(channel).oauth_status(flow_id),
            flow_id=flow_id,
        )

    @staticmethod
    def _cancelled_oauth_flow(
        flow_id: str,
        binding: OAuthFlowBinding,
    ) -> OAuthFlowState:
        if binding.source_id is None or binding.vendor is None:
            raise ModelHubError("flow_not_found", status=404)
        return OAuthFlowState(
            flow_id=flow_id,
            source_id=binding.source_id,
            vendor=binding.vendor,
            state="cancelled",
            auth_url=None,
            device_code=None,
            expects="none",
            instructions_key=None,
            error_key=None,
            expires_at_iso=binding.expires_at_iso,
            credential_ref=None,
            channel=binding.channel,
        )

    @staticmethod
    def _flow_payload(
        flow: OAuthFlowState,
        binding: OAuthFlowBinding,
    ) -> dict:
        return _oauth_payload(
            flow,
            channel=binding.channel,
            intent=binding.intent,
            client_nonce=binding.client_nonce,
            expires_at_iso=binding.expires_at_iso,
        )

    async def _replay_nonce_flow(self, flow_id: str) -> dict:
        binding = self._oauth_binding(flow_id)
        if binding.terminal_state == "cancelled":
            flow = self._cancelled_oauth_flow(flow_id, binding)
        else:
            flow = await self._oauth_status(flow_id, binding.channel)
            self._raise_if_flow_expired(flow_id, flow)
            flow, repair_result = await self._materialize_completed_oauth(
                flow_id,
                binding,
                flow,
            )
            if repair_result is not None:
                return {
                    "flow": self._flow_payload(flow, binding),
                    **repair_result,
                }
        return self._oauth_result(flow_id, flow)

    async def _discard_started_oauth_flow(
        self,
        flow: OAuthFlowState,
        channel: OAuthChannel,
    ) -> bool:
        if channel == "hub":
            await self._discard_unbound_hub_flow(flow)
            return True
        try:
            await self.native_oauth_adapter.cancel_oauth(flow.flow_id)
        except Exception:
            return False
        return True

    async def _discover(
        self,
        source: ModelHubSourceConfig,
        *,
        start_engine: bool = True,
    ) -> Collection[DiscoveredModel]:
        if source.protocol == "search":
            return []
        if source.supply_channel == "native_cli":
            return await self._discover_native(source)
        if not source.credential_ref:
            return [
                DiscoveredModel(id=model.id)
                for model in source.models
                if not model.retired
            ]
        return await self._engine_call(self.adapter.discover_models(
            source.vendor, source.protocol, source.base_url, source.credential_ref, start_engine=start_engine,
        ))

    async def _discover_native(self, source: ModelHubSourceConfig) -> list[DiscoveredModel]:
        """Ask the CLI that runs this Source's turns, under the gate that admits those turns."""

        backend = cast(BackendName, _NATIVE_VENDOR_BACKENDS.get(source.vendor))
        listed: Mapping[str, tuple[str, ...] | None] = {}
        try:
            if self.ask_source_cli and await self._read_native_ready(backend, source):
                listed = await self.ask_source_cli(backend, source.id)
        except Exception as exc:
            # A CLI error may carry account context.
            logger.info("Native Source %s did not list its models (%s)", source.id, type(exc).__name__)
        if not listed:
            raise ModelHubError("discovery_failed", status=502)
        return [DiscoveredModel(id=mid, reasoning_efforts=efforts) for mid, efforts in listed.items()]

    def _guess_native_models(
        self, source: ModelHubSourceConfig,
    ) -> list[tuple[str, Literal["upstream", "catalog"]]]:
        """What a native Source offers from its sign-in until its CLI answers for it.

        Every row it had stays and this release's own list joins them, all undated: guesses, not a listing.
        """

        overrides = self._merge_discovered_models(
            source, [DiscoveredModel(id=model_id) for model_id in _native_model_ids(source.vendor)],
        )
        source.last_discovered_at = None
        for model in source.models:
            model.discovered_at = None
        return overrides

    async def _check_api_key_models(
        self, source: ModelHubSourceConfig, *, secret: str | None = None,
    ) -> list[DiscoveredModel] | None:
        """Only a gated listing accepts a key; failed inventory is not rejection."""
        result = await self._engine_call(self.adapter.check_api_key_models(
            source.vendor,
            source.protocol,
            source.base_url,
            secret=secret,
            credential_ref=source.credential_ref if secret is None else None,
            timeout=_SOURCE_DISCOVERY_TIMEOUT_SECONDS,
        ))
        if result.authenticated is False:
            raise ModelHubError(
                "discovery_failed", status=422,
                detail="modelHub.errors.authentication_failed",
            )
        if result.authenticated is True:
            source.verification_pending = None
        return list(result.models) if result.models is not None else None

    @staticmethod
    def _observation_protocols(
        vendor: str,
        payload: Mapping[str, Any],
    ) -> tuple[str, ...]:
        pinned_protocol = pinned_api_key_protocol(vendor)
        if "protocol" not in payload:
            if pinned_protocol is not None:
                if pinned_protocol == "search":
                    raise ModelHubError("discovery_failed")
                return (pinned_protocol,)
            if vendor == "custom":
                # Google is explicit API/config admission in v11, not a new
                # automatic probe or picker option. Its generation path needs
                # a model, which non-inference observation must not invent.
                return tuple(protocol for protocol in MODEL_PROTOCOLS if protocol != "google")
            raise ModelHubError("discovery_failed")
        requested = payload.get("protocol")
        if not isinstance(requested, str) or requested not in MODEL_PROTOCOLS:
            raise ModelHubError("discovery_failed")
        if pinned_protocol is not None and requested != pinned_protocol:
            raise ModelHubError("discovery_failed")
        try:
            validate_model_hub_protocol_vendor(vendor, requested)
        except ValueError:
            raise ModelHubError("discovery_failed") from None
        return (requested,)

    @staticmethod
    def _observation_payload(observation: SourceObservation) -> dict:
        return {
            "contract_version": CONTRACT_VERSION,
            "outcome": observation.outcome.value,
            "reachable": observation.reachable,
            "authenticated": (
                "authenticated"
                if observation.authenticated is True
                else "rejected"
                if observation.authenticated is False
                else "unknown"
            ),
            "protocol": observation.protocol,
            "discovery": observation.discovery.value,
            "models": list(observation.model_ids),
            "model_metadata": [
                {
                    "id": model.id,
                    "supported_parameters": (
                        list(model.supported_parameters)
                        if model.supported_parameters is not None
                        else None
                    ),
                }
                for model in observation.models
            ],
        }

    @staticmethod
    def _validate_observation(observation: SourceObservation) -> SourceObservation:
        try:
            validated = validate_source_observation(observation)
        except (TypeError, ValueError):
            raise ModelHubError("discovery_failed", status=502)
        if any(canonical_model_id(model.id) is None for model in validated.models):
            raise ModelHubError("discovery_failed", status=502)
        try:
            for model in validated.models:
                for parameter in model.supported_parameters or ():
                    parameter.encode("utf-8")
        except UnicodeEncodeError:
            raise ModelHubError("discovery_failed", status=502) from None
        if contains_credential_material(
            [
                {
                    "id": model.id,
                    "supported_parameters": model.supported_parameters,
                }
                for model in validated.models
            ]
        ):
            raise ModelHubError("discovery_failed", status=502)
        return validated

    async def _observe_provisioned_credential(
        self,
        vendor: str,
        base_url: str | None,
        credential_ref: str,
        protocol_order: tuple[str, ...],
    ) -> SourceObservation:
        from vibe.model_hub_runtime.state import EngineCredentialStorageError

        try:
            observation = await self.adapter.observe_source(
                vendor,
                base_url,
                credential_ref,
                protocol_order,
            )
        except EngineCredentialStorageError as exc:
            raise self._credential_storage_failure(exc) from None
        except asyncio.TimeoutError:
            observation = make_source_observation(
                outcome=ObservationOutcome.TIMEOUT,
                reachable=None,
                authenticated=None,
                protocol=None,
                discovery=ObservationDiscovery.NOT_ATTEMPTED,
                models=(),
            )
        except EngineUnavailableError:
            raise ModelHubError("engine_down", status=503) from None
        except asyncio.CancelledError:
            raise
        except Exception:
            observation = make_source_observation(
                outcome=ObservationOutcome.ADAPTER_ERROR,
                reachable=None,
                authenticated=None,
                protocol=None,
                discovery=ObservationDiscovery.NOT_ATTEMPTED,
                models=(),
            )
        validated = self._validate_observation(observation)
        if (
            len(protocol_order) == 1
            and validated.protocol is not None
            and validated.protocol != protocol_order[0]
        ):
            raise ModelHubError("discovery_failed", status=502)
        return validated

    async def _require_proven_observation(
        self,
        vendor: str,
        base_url: str | None,
        credential_ref: str,
        protocol_order: tuple[str, ...],
    ) -> SourceObservation:
        """Require a persistable protocol owner before Source persistence."""

        observation = await self._observe_provisioned_credential(
            vendor,
            base_url,
            credential_ref,
            protocol_order,
        )
        if (
            observation.outcome is not ObservationOutcome.OBSERVED
            or observation.protocol is None
        ):
            detail_by_outcome = {
                ObservationOutcome.AMBIGUOUS: "modelHub.errors.ambiguous_source",
                ObservationOutcome.UNREACHABLE: "modelHub.errors.source_unreachable",
                ObservationOutcome.AUTHENTICATION_FAILED: "modelHub.errors.authentication_failed",
                ObservationOutcome.ADAPTER_ERROR: "modelHub.errors.observation_failed",
                ObservationOutcome.TIMEOUT: "modelHub.errors.source_timeout",
            }
            # An adapter error may carry authoritative reachability (for example,
            # a reachable endpoint returning an unsupported response), or no
            # reachability evidence at all after an unclassified adapter failure.
            # Only the former justifies copy that says we connected.
            detail = detail_by_outcome.get(observation.outcome)
            if (
                observation.outcome is ObservationOutcome.ADAPTER_ERROR
                and observation.reachable is None
            ):
                detail = "modelHub.errors.adapter_error"
            raise ModelHubError(
                "discovery_failed",
                status=422,
                detail=detail,
                data={"observation": self._observation_payload(observation)},
            )
        return observation

    async def _observe_source_payload(
        self,
        payload: Mapping[str, Any],
        *,
        require_proven: bool = False,
        auth_scheme: str | None = None,
        on_reserved: Callable[[str], None] | None = None,
    ) -> SourceObservation:
        if set(payload) - {"vendor", "base_url", "key", "protocol"}:
            raise ModelHubError("discovery_failed")
        vendor = payload.get("vendor")
        try:
            vendor = normalize_model_hub_vendor_id(vendor)
        except ValueError:
            raise ModelHubError("discovery_failed")
        base_url = _validated_base_url(payload.get("base_url"))
        key = payload.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ModelHubError("discovery_failed")
        protocol_order = self._observation_protocols(vendor, payload)
        transient_ref = await _provision_transient_credential_with_cancellation_ownership(
            self,
            vendor,
            key.strip(),
            base_url,
            **({"auth_scheme": auth_scheme} if auth_scheme is not None else {}),
            on_reserved=on_reserved,
        )
        try:
            if require_proven:
                return await self._require_proven_observation(
                    vendor,
                    base_url,
                    transient_ref,
                    protocol_order,
                )
            return await self._observe_provisioned_credential(
                vendor,
                base_url,
                transient_ref,
                protocol_order,
            )
        finally:
            await _rollback_credential_before_settling(
                self,
                "observation",
                transient_ref,
            )

    async def _require_proven_source_payload(
        self,
        payload: Mapping[str, Any],
        *, auth_scheme: str | None = None, on_reserved: Callable[[str], None] | None = None,
    ) -> SourceObservation:
        return await self._observe_source_payload(
            payload, require_proven=True, on_reserved=on_reserved,
            **({"auth_scheme": auth_scheme} if auth_scheme is not None else {}),
        )

    async def _provision_oauth_credential(
        self,
        source_id: str,
        vendor: str,
        material: Mapping[str, object],
        *, on_reserved: Callable[[str], None] | None = None,
    ) -> str:
        return await self.adapter.provision_oauth_credential(
            source_id,
            vendor,
            material,
            on_reserved=on_reserved,
        )

    async def observe_source(self, payload: object) -> dict:
        if not isinstance(payload, dict):
            raise ModelHubError("discovery_failed")
        observation = await self._observe_source_payload(payload)
        return {"observation": self._observation_payload(observation)}

    def _record_event(self, **event_fields: Any) -> None:
        try:
            source_ids = {
                source.id
                for source in self.store.load().sources
            }
            for field in ("from_source", "to_source"):
                source_id = event_fields.get(field)
                if source_id is not None and source_id not in source_ids:
                    raise ValueError(
                        f"Resolution event names unknown {field}"
                    )
            self.events.append(build_resolution_event(**event_fields))
        except Exception:
            # Resolution telemetry is best effort and must never affect routing.
            logger.warning("Failed to persist Model Hub resolution event")

    async def _retire_credential(self, ref: str, revoke: Callable[[str], Awaitable[None]]) -> None:
        # A source id (including a stale journal id) is not proof of sole ownership.
        if ref not in (await asyncio.to_thread(self.store.load)).reserved_credential_refs:
            await revoke(ref)

    async def _rollback_credential(
        self,
        source_id: str,
        credential_ref: str,
        *,
        operation: RevocationOperation | None = None,
    ) -> bool:
        config = self.store.load()
        if credential_ref in config.reserved_credential_refs:
            return True
        source = next((candidate for candidate in config.sources if candidate.id == source_id), None)
        resolved_operation = operation or (
            "revoke_search_credential"
            if source is not None and source.protocol == "search"
            else "revoke_credential"
        )
        if resolved_operation == "revoke_search_credential":
            revoker = self.adapter.revoke_search_credential
        elif resolved_operation == "revoke_api_key_credential":
            revoker = self.adapter.revoke_api_key_credential
        else:
            revoker = self.adapter.revoke_credential
        journaled = False
        try:
            if resolved_operation == "revoke_credential":
                self.revocations.add(source_id, credential_ref)
            else:
                self.revocations.add(
                    source_id,
                    credential_ref,
                    operation=resolved_operation,
                )
        except OSError:
            pass
        else:
            journaled = True
        try:
            await revoker(credential_ref)
        except Exception:
            return journaled
        if not journaled:
            return True
        try:
            self.revocations.remove(source_id, credential_ref)
        except OSError:
            # A replayed revoke is safer than losing the only durable ref.
            pass
        return True

    async def _rollback_replacement(
        self,
        source_id: str,
        replacement_ref: str,
        old_credential_ref: str | None,
        *,
        old_revocation_recorded: bool,
    ) -> None:
        if old_revocation_recorded and old_credential_ref:
            try:
                self.revocations.remove(source_id, old_credential_ref)
            except OSError:
                pass
        if replacement_ref != old_credential_ref:
            await _require_credential_cleanup(
                self,
                source_id,
                replacement_ref,
            )

    async def _cleanup_orphaned_hub_material(
        self,
        source_id: str,
        credential_ref: str,
    ) -> None:
        if credential_ref in self.store.load().reserved_credential_refs:
            return
        journaled = False
        try:
            self.revocations.add(
                source_id,
                credential_ref,
                operation="cleanup_orphaned_oauth_material",
            )
        except OSError:
            pass
        else:
            journaled = True
        try:
            cleaned = await self.adapter.cleanup_orphaned_oauth_material(
                credential_ref
            )
        except Exception:
            cleaned = False
        if not cleaned:
            if not journaled:
                raise ModelHubError("engine_down", status=503)
            return
        if journaled:
            try:
                self.revocations.remove(source_id, credential_ref)
            except OSError:
                pass

    async def _mark_same_handle_reauth_needs_action(self, source_id: str) -> None:
        # The engine may replace OAuth material behind the same opaque ref.
        # Without an old snapshot, fail closed instead of restoring stale supply.
        previous = self.store.load()
        config = self._clone_config(previous)
        source = self._source(config, source_id)
        # The material behind the ref may be the new grant's: the Source no longer has the earlier one's identity.
        self._mark_source_unverified(source)
        source.models = [
            model
            for model in source.models
            if model.provenance == "manual" or model.retired
        ]
        source.state = ModelHubSourceStateConfig(
            status="needs_action",
            detail_key="models.source.needs_action.oauth_expired",
        )
        await self._commit_synced(
            previous,
            config,
            rollback_on_sync_failure=False,
        )
        self.quota.forget(source_id)
        await self.quota.flush_persisted()

    async def _discard_unbound_hub_flow(self, flow: OAuthFlowState) -> None:
        if flow.credential_ref:
            await _require_credential_cleanup(
                self,
                flow.source_id,
                flow.credential_ref,
            )
            return
        try:
            await self.adapter.cancel_oauth(flow.flow_id)
        except Exception:
            pass

    def _raise_if_flow_expired(self, flow_id: str, flow: OAuthFlowState) -> None:
        if not flow.expires_at_iso or flow.state in {"success", "failed", "cancelled"}:
            return
        try:
            expired = parse_model_hub_timestamp(flow.expires_at_iso) <= self.now()
        except ValueError:
            return
        if expired:
            self.oauth_flows.forget(flow_id)
            raise ModelHubError("flow_expired", status=410)

    def _apply_discovered_models(
        self,
        source: ModelHubSourceConfig,
        manual_models: list[ModelHubModelConfig],
        discovered: list[DiscoveredModel],
        *,
        allow_empty: bool = False,
        catalog_efforts_by_model: Mapping[str, tuple[str, ...]] | None = None,
    ) -> list[tuple[str, Literal["upstream", "catalog"]]]:
        # Admit the canonical form, not the text upstream happened to send: what
        # is stored here is what resolution compares and what usage meters, and a
        # listing that names one model twice under two spellings is a failed
        # discovery, not two models.
        canonical = [canonical_model_id(model.id) for model in discovered]
        if (
            (not allow_empty and not discovered and not manual_models)
            or any(
                model_id is None or contains_credential_material(model_id)
                for model_id in canonical
            )
            or len(set(canonical)) != len(canonical)
        ):
            raise ModelHubError("discovery_failed", status=502)
        canonical_models = [
            DiscoveredModel(
                id=model_id,
                supported_parameters=model.supported_parameters,
                reasoning_efforts=model.reasoning_efforts,
            )
            for model, model_id in zip(discovered, canonical)
            if model_id is not None
        ]
        discovered_at = self.now().isoformat()
        manual_model_ids = {model.id for model in manual_models}
        existing_by_id = {model.id: model for model in source.models}
        retired_models = [
            model
            for model in source.models
            if model.provenance == "discovered" and model.retired
        ]
        retired_model_ids = {model.id for model in retired_models}
        discovered_by_id = {model.id: model for model in canonical_models}
        overrides: list[tuple[str, Literal["upstream", "catalog"]]] = []
        if catalog_efforts_by_model is None:
            catalog_efforts_by_model = bundled_catalog_wire_efforts_by_model()

        def apply_tiers(
            model: ModelHubModelConfig,
            metadata: DiscoveredModel | None,
        ) -> None:
            resolution = resolve_reasoning_tiers(
                protocol=source.protocol,
                model_id=model.id,
                supported_parameters=(
                    metadata.supported_parameters if metadata is not None else None
                ),
                declared_efforts=metadata.reasoning_efforts if metadata is not None else None,
                existing_efforts=model.reasoning_efforts,
                existing_source=model.reasoning_efforts_source,
                catalog_efforts_by_model=catalog_efforts_by_model,
            )
            if (
                model.reasoning_efforts
                and model.reasoning_efforts_source == "user"
                and resolution.source in {"upstream", "catalog"}
            ):
                overrides.append((model.id, resolution.source))
            model.reasoning_efforts = list(resolution.efforts)
            model.reasoning_efforts_source = resolution.source

        discovered_models = []
        for metadata in canonical_models:
            model_id = metadata.id
            if model_id in manual_model_ids or model_id in retired_model_ids:
                continue
            existing = existing_by_id.get(model_id)
            model = ModelHubModelConfig(
                id=model_id,
                provenance="discovered",
                reasoning_efforts=list(existing.reasoning_efforts) if existing else [],
                reasoning_efforts_source=(
                    existing.reasoning_efforts_source if existing else None
                ),
                display_name=existing.display_name if existing else None,
                discovered_at=discovered_at,
            )
            apply_tiers(model, metadata)
            discovered_models.append(model)

        for model in (*retired_models, *manual_models):
            apply_tiers(model, discovered_by_id.get(model.id))
        source.models = discovered_models + retired_models + manual_models
        source.last_discovered_at = discovered_at
        return overrides

    def _record_reasoning_tier_overrides(
        self,
        source: ModelHubSourceConfig,
        overrides: Iterable[tuple[str, Literal["upstream", "catalog"]]],
    ) -> None:
        for model_id, managed_source in overrides:
            self._record_event(
                agent="system",
                kind="reasoning_efforts_override",
                model_id=model_id,
                reason=f"{managed_source}_tiers",
                from_source=source.id,
                from_label=source.display_name,
                now=self.now(),
            )

    async def _finalize_source_discovery(
        self,
        previous: ModelHubConfig,
        updated: ModelHubConfig,
        source: ModelHubSourceConfig,
        discovered: list[DiscoveredModel] | None,
        *,
        force: bool,
        confirmed_remove_hops: object,
        confirmed_interruptions: object,
    ) -> tuple[list[dict], list[dict]]:
        """Commit inventory atomically, preserving it when a key check cannot list."""

        overrides = []
        if discovered is not None:
            manual = [model for model in source.models if model.provenance == "manual"]
            overrides = self._apply_discovered_models(
                source,
                manual,
                discovered,
                allow_empty=True,
            )
        listed = next((item for item in previous.sources if item.id == source.id), None)
        if not (
            listed is not None
            and (listed.state.status == "cooldown" or listed.state.detail_key == _REVOKED_DETAIL
                 or await self._confirmed_subscription_expiry(listed))
            and source_identity(listed) == source_identity(source)
        ):
            # Listing models need not contact the provider. It cannot retire a cooldown,
            # a revoked mark, or a confirmed subscription expiry on the same grant.
            source.state = ModelHubSourceStateConfig(status="standby")
        removed_hops, interrupted = await self._guard_inventory_mutation(
            previous,
            updated,
            source.id,
            force=force,
            confirmed_remove_hops=confirmed_remove_hops,
            confirmed_interruptions=confirmed_interruptions,
        )
        seeded_vibey = (
            discovered is not None
            and updated.vibey_supply_pending
            and self._seed_vibey(updated)
        )
        await self._commit_synced(previous, updated)
        if seeded_vibey:
            await self._announce_vibey_seed()
        if discovered is not None:
            await run_owned_in_thread(record_listing, source, discovered)
            await run_owned_in_thread(record_context, source, discovered)
        self._record_reasoning_tier_overrides(source, overrides)
        return removed_hops, interrupted

    async def _commit_new_source_locked(
        self,
        source: ModelHubSourceConfig,
        *,
        previous: Optional[ModelHubConfig] = None,
        display_name_defaulted: bool = False,
    ) -> None:
        previous = previous or self.store.load()
        config = self._clone_config(previous)
        if any(item.id == source.id for item in config.sources):
            raise ModelHubError("migration_item_conflict", status=409)
        if source.kind == "subscription" and display_name_defaulted:
            names = {item.display_name for item in config.sources}
            seed = source.display_name
            number = 2
            while source.display_name in names:
                suffix = f" {number}"
                source.display_name = f"{seed[:64 - len(suffix)]}{suffix}"
                number += 1
        config.sources.append(source)
        if source.protocol == "search":
            _maintain_search_service_order(config, source.id, add=True)
        self._apply_source_placement(config, source)
        seeded = config.vibey_supply_pending and self._seed_vibey(config)
        await self._commit_synced(previous, config)
        if seeded:
            await self._announce_vibey_seed()

    def _apply_source_placement(
        self,
        config: ModelHubConfig,
        source: ModelHubSourceConfig,
        backends: Iterable[str] = MODEL_HUB_BACKENDS,
    ) -> None:
        """Append to eligible backend defaults, leaving existing priorities and overrides alone."""

        for backend in backends:
            if backend == "vibey" and config.vibey_supply_pending:
                # Its seed places every Source at once, once the mutation's
                # Sources are final (see _seed_vibey).
                continue
            agent = config.agents[backend]
            if not self._eligible_for_agent(source, backend) or source.id in agent.sources.order:
                continue
            if source.kind == "subscription" and not self._subscription_serves_backend(agent, source, backend):
                continue
            agent.sources.order.append(source.id)

    @staticmethod
    def _subscription_serves_backend(
        agent: ModelHubAgentSupplyConfig,
        source: ModelHubSourceConfig,
        backend: BackendName,
    ) -> bool:
        if (
            backend not in _NATIVE_VENDOR_BACKENDS.values()
            or _NATIVE_VENDOR_BACKENDS.get(source.vendor) == backend
        ):
            # A backend that is no one vendor's client (OpenCode, Vibey)
            # reaches every vendor, and the vendor's own Agent serves its
            # subscription even when the catalog is ahead of the backend's menu.
            return True
        if not agent.models or not any(not model.retired for model in source.models):
            return False
        # Another backend serves it only where the catalogs overlap.
        return any(
            _matching_v1_model_id(
                backend=backend,
                requested_model=model.id,
                source=source,
                include_manual=True,
            ) is not None
            for model in agent.models
        )

    def _matching_menu_model_hops(
        self,
        config: ModelHubConfig,
        backend: BackendName,
        menu_model: str,
    ) -> tuple[ModelHubRouteHopConfig, ...]:
        """Expose matching inventory evidence for a prospective catalog row."""

        automatic = replace(
            config,
            agents={**config.agents, backend: replace(
                config.agents[backend],
                routes={},
                models=[ModelHubBackendModelConfig(id=menu_model, origin="manual")],
            )},
        )
        route = effective_model_route(automatic, backend, menu_model)
        return route.hops if route.route_origin == "automatic" else ()

    @staticmethod
    def _agent_menu_model_ids(agent: ModelHubAgentSupplyConfig) -> tuple[str, ...]:
        return tuple(model.id for model in agent.models)

    def _added_to(self, source_id: str) -> list[dict]:
        config = self.store.load()
        result: list[dict] = []
        for backend in MODEL_HUB_BACKENDS:
            agent = config.agents[backend]
            for menu_model in self._agent_model_ids(agent, self._requested_model(agent)):
                route = effective_model_route(config, cast(BackendName, backend), menu_model)
                for position, hop in enumerate(route.hops, start=1):
                    if hop.source_id == source_id:
                        result.append(
                            {
                                "backend": backend,
                                "menu_model": menu_model,
                                "source_id": source_id,
                                "model_id": hop.model_id,
                                "position": position,
                            }
                        )
        return result

    def _adopted_by(
        self,
        source_id: str,
        config: ModelHubConfig | None = None,
    ) -> list[dict]:
        config = config or self.store.load()
        result = [
            {"backend": backend, "menu_model": menu_model}
            for backend in MODEL_HUB_BACKENDS
            if config.agents[backend].mode == "hub"
            for menu_model in self._agent_model_ids(config.agents[backend], self._requested_model(config.agents[backend]))
            if any(
                hop.source_id == source_id
                for hop in effective_model_route(config, cast(BackendName, backend), menu_model).hops
            )
        ]
        result.sort(key=lambda item: (item["backend"], item["menu_model"]))
        return result

    def _source_payload(
        self,
        source: ModelHubSourceConfig,
        config: ModelHubConfig | None = None,
    ) -> dict:
        if source.credential_ref in self.recovery.unreadable():
            source = unreadable_source_view(source)
        payload = annotate_source(source, source.to_payload())
        # Keep the Source schema and existing action affordances. Never project one
        # model's failure as the health of a Source with usable siblings.
        listed = [source.state_for(model.id) for model in source.models if not model.retired]
        if listed and all(state.status in {"needs_action", "error", "cooldown"} for state in listed):
            actions = [s for s in listed if s.status != "cooldown"]
            if actions:
                payload["state"] = next((s for s in actions if s.status == "needs_action"), actions[0]).to_payload()
            else:
                payload["state"] = min(listed, key=lambda s: parse_model_hub_timestamp(s.retry_at)).to_payload()
        observed_at = self.now()
        for model in payload["models"]:
            model.setdefault("retired", False)
            refused = self._refused_efforts(source, model["id"], observed_at)
            if refused:
                model["refused_efforts"] = refused
        payload["adopted_by"] = self._adopted_by(source.id, config)
        if source.protocol == "search":
            payload["trial_pending"] = self.search_reenable_trial_pending(source.id)
        return self._source_account_payload(payload)

    def _source_account_payload(self, payload: dict) -> dict:
        payload.pop("manual_test_identity", None)
        payload.pop("subscription_times", None)
        payload.pop("model_states", None)
        # Resolve from the current binding on every presentation, including
        # pre-existing subscriptions and grants changed by re-authentication.
        # Adapters without this optional metadata surface retain persisted labels.
        reader = getattr(self.adapter, "subscription_account_label", None)
        if (
            callable(reader)
            and payload["kind"] == "subscription"
            and payload["supply_channel"] == "hub"
            and payload.get("credential_ref")
        ):
            payload["account_label"] = reader(payload["id"], payload["vendor"], payload["credential_ref"])
        return payload

    def _source_creation_result(self, source: dict) -> dict:
        source = dict(source)
        if source.get('vendor') == 'gemini' and source.get('kind') == 'subscription':
            annotate_source(ModelHubSourceConfig.from_payload(source), source)
        for model in source["models"]:
            model.setdefault("retired", False)
        source = {
            **source,
            "adopted_by": self._adopted_by(source["id"]),
        }
        return {
            "source": self._source_account_payload(source),
            "added_to": self._added_to(source["id"]),
            "adopted_by": self._adopted_by(source["id"]),
        }

    async def _create_oauth_source(
        self,
        manual_models: list[ModelHubModelConfig],
        *,
        display_name: str,
        billing: Literal["monthly", "metered"],
        created_at: str,
        oauth_ref: str,
        channel: Literal["native_cli", "hub"],
        vendor: str,
        display_name_defaulted: bool = False,
        completed_flow: Optional[OAuthFlowState] = None,
        idempotent: bool = False,
    ) -> dict:
        # Claim and consume a completed flow under the aggregate lock. This
        # prevents a duplicate browser retry from revoking the winning source's
        # credential while still retaining rollback ownership before discovery.
        self._ensure_config_writable()
        async with self._mutation_lock:
            rollback_credential_ref: Optional[str] = None
            source_id = ""
            persisted = False
            try:
                binding = self._oauth_binding(oauth_ref)
                if binding.channel != channel:
                    raise ModelHubError("flow_not_found", status=404)
                if binding.completed:
                    existing = self._completed_oauth_source(binding)
                    if idempotent and existing is not None:
                        return existing.to_payload()
                    raise ModelHubError("flow_not_found", status=404)
                flow = completed_flow or await self._oauth_status(oauth_ref, binding.channel)
                if flow.state != "success" or (channel == "hub" and not flow.credential_ref):
                    raise ModelHubError("flow_not_found", status=404)
                if (
                    flow.vendor != vendor
                    or flow.vendor != binding.vendor
                    or flow.source_id != binding.source_id
                ):
                    raise ModelHubError("flow_not_found", status=404)

                source_id = flow.source_id
                previous = self.store.load()
                existing = next((item for item in previous.sources if item.id == source_id), None)
                if idempotent and existing is not None and self._source_matches_binding(existing, binding):
                    try:
                        self.oauth_flows.complete(oauth_ref)
                    except (KeyError, OSError):
                        pass
                    return existing.to_payload()
                if existing is not None:
                    raise ModelHubError("migration_item_conflict", status=409)
                if channel == "native_cli":
                    occupied = self._existing_native_source(previous, vendor)
                    if occupied is not None:
                        # A second provider flow can finish after the first one
                        # committed. Re-check under the mutation lock and clean
                        # the losing native flow before surfacing the singleton
                        # conflict, so it cannot materialize a second Source.
                        cleanup_confirmed = await self._discard_started_oauth_flow(
                            flow,
                            channel,
                        )
                        if not cleanup_confirmed:
                            raise ModelHubError("engine_down", status=503)
                        try:
                            self.oauth_flows.forget(oauth_ref)
                        except OSError:
                            pass
                        raise ModelHubError(
                            "native_source_already_exists",
                            status=409,
                            detail="modelHub.errors.native_subscription_exists",
                            data={"existing_source_id": occupied.id},
                        )
                account_label: str | None = None
                state = ModelHubSourceStateConfig(status="standby")
                discovered: Collection[DiscoveredModel] | None
                if channel == "hub":
                    rollback_credential_ref = cast(str, flow.credential_ref)
                    observation = await self._observe_provisioned_credential(
                        vendor,
                        None,
                        rollback_credential_ref,
                        MODEL_PROTOCOLS,
                    )
                    # Completed consent supplies credential custody, not proof
                    # that a model call works. Its vendor fixes the interface.
                    protocol = observation.protocol or _FIXED_BACKEND_PROTOCOLS.get(
                        _NATIVE_VENDOR_BACKENDS.get(vendor, vendor),
                    )
                    if protocol is None:
                        raise ModelHubError("discovery_failed")
                    if observation.discovery is ObservationDiscovery.SUCCEEDED:
                        discovered = observation.models
                    elif observation.discovery is ObservationDiscovery.FAILED:
                        discovered = None
                        state = ModelHubSourceStateConfig(
                            status="error",
                            detail_key="models.source.error.unclassified",
                        )
                    else:
                        discovered = None
                        if observation.authenticated is False:
                            state = ModelHubSourceStateConfig(
                                status="needs_action",
                                detail_key="models.source.needs_action.oauth_expired",
                            )
                else:
                    backend = _NATIVE_VENDOR_BACKENDS.get(vendor)
                    protocol = (
                        _FIXED_BACKEND_PROTOCOLS.get(backend)
                        if backend is not None
                        else None
                    )
                    if protocol is None:
                        raise ModelHubError("discovery_failed")
                    try:
                        source_status = self.native_oauth_adapter.completed_source_status(oauth_ref)
                    except KeyError:
                        raise ModelHubError("flow_not_found", status=404) from None
                    except NativeOAuthUnavailableError:
                        raise ModelHubError("engine_down", status=503) from None
                    except Exception:
                        raise ModelHubError("engine_down", status=503) from None
                    account_label = source_status.account_label
                    state = (
                        ModelHubSourceStateConfig(status="standby")
                        if source_status.signed_in
                        else ModelHubSourceStateConfig(
                            status="needs_action",
                            detail_key="models.source.needs_action.oauth_expired",
                        )
                    )
                    discovered = None
                source_payload: dict[str, Any] = {
                    "id": source_id,
                    "created_at": created_at,
                    "kind": "subscription",
                    "vendor": vendor,
                    "display_name": display_name,
                    "protocol": protocol,
                    "base_url": None,
                    "supply_channel": channel,
                    "billing": billing,
                    "state": state.to_payload(),
                    "usage": ModelHubSourceUsageConfig().to_payload(),
                    "models": [model.to_payload() for model in manual_models],
                }
                if rollback_credential_ref is not None:
                    source_payload["credential_ref"] = rollback_credential_ref
                if account_label is not None:
                    source_payload["account_label"] = account_label
                try:
                    source = ModelHubSourceConfig.from_payload(source_payload)
                except (TypeError, ValueError):
                    raise ModelHubError("discovery_failed") from None
                if channel == "hub":
                    self._mark_source_unverified(source)
                if (
                    channel == "hub"
                    and observation.outcome is not ObservationOutcome.OBSERVED
                    and observation.authenticated is not False
                ):
                    try:
                        discovered = await self._discover(source)
                    except ModelHubError as exc:
                        if exc.code != "discovery_failed":
                            raise
                        # Inventory is optional and never verifies the login.
                        discovered = None
                if channel == "native_cli":
                    self._guess_native_models(source)
                elif discovered is not None:
                    self._apply_discovered_models(
                        source,
                        manual_models,
                        discovered,
                        allow_empty=True,
                    )
                else:
                    catalog_efforts_by_model = (
                        bundled_catalog_wire_efforts_by_model()
                    )
                    for model in source.models:
                        resolution = resolve_reasoning_tiers(
                            protocol=source.protocol,
                            model_id=model.id,
                            existing_efforts=model.reasoning_efforts,
                            existing_source=model.reasoning_efforts_source,
                            catalog_efforts_by_model=catalog_efforts_by_model,
                        )
                        model.reasoning_efforts = list(resolution.efforts)
                        model.reasoning_efforts_source = resolution.source
                try:
                    source = ModelHubSourceConfig.from_payload(source.to_payload())
                except (TypeError, ValueError):
                    raise ModelHubError("discovery_failed") from None
                await self._commit_new_source_locked(
                    source,
                    previous=previous,
                    display_name_defaulted=display_name_defaulted,
                )
                persisted = True
                if channel == "native_cli":
                    self._request_discovery_pass(max_age=None)
                if discovered is not None:
                    await run_owned_in_thread(record_listing, source, discovered)
                try:
                    self.oauth_flows.complete(oauth_ref)
                except (KeyError, OSError):
                    pass
                return source.to_payload()
            except asyncio.CancelledError:
                persisted = self._persisted_credential(
                    self.store.load(),
                    source_id,
                    rollback_credential_ref,
                )
                if rollback_credential_ref is not None and not persisted:
                    await _rollback_credential_before_settling(
                        self,
                        source_id,
                        rollback_credential_ref,
                    )
                    try:
                        self.oauth_flows.forget(oauth_ref)
                    except OSError:
                        pass
                raise
            except Exception:
                if rollback_credential_ref is not None and not persisted:
                    await _require_credential_cleanup(
                        self,
                        source_id,
                        rollback_credential_ref,
                    )
                    try:
                        self.oauth_flows.forget(oauth_ref)
                    except OSError:
                        pass
                raise

    @staticmethod
    def _source_matches_binding(
        source: ModelHubSourceConfig,
        binding: OAuthFlowBinding,
    ) -> bool:
        return (
            source.kind == "subscription"
            and source.supply_channel == binding.channel
            and source.vendor == binding.vendor
        )

    def _completed_oauth_source(
        self,
        binding: OAuthFlowBinding,
    ) -> ModelHubSourceConfig | None:
        if binding.source_id is None:
            return None
        source = next(
            (item for item in self.store.load().sources if item.id == binding.source_id),
            None,
        )
        if source is None or not self._source_matches_binding(source, binding):
            return None
        return source

    def _completed_oauth_flow(
        self,
        flow_id: str,
        binding: OAuthFlowBinding,
    ) -> OAuthFlowState | None:
        source = self._completed_oauth_source(binding)
        if binding.intent == "reauth" and not binding.completed:
            return None
        if source is None:
            if binding.completed:
                try:
                    self.oauth_flows.forget(flow_id)
                except OSError:
                    pass
                raise ModelHubError("flow_not_found", status=404)
            return None
        if not binding.completed:
            try:
                self.oauth_flows.complete(flow_id)
            except (KeyError, OSError):
                pass
        failed = binding.intent == "create" and source.state.status == "error"
        application_failed = False
        if binding.channel == "native_cli" and binding.vendor == "anthropic" and not failed:
            try:
                # The existing flow retains this historical receipt for its
                # normal TTL. No status CLI or new persistence is involved.
                receipt = self.native_oauth_adapter.completed_source_status(flow_id)
                application_failed = getattr(receipt, "application_failed", False) is True
            except (KeyError, NativeOAuthUnavailableError):
                pass  # An expired receipt does not undo a saved Source.
        return OAuthFlowState(
            flow_id=flow_id,
            source_id=source.id,
            vendor=source.vendor,
            state="failed" if failed else "success",
            auth_url=None,
            device_code=None,
            expects="none",
            instructions_key=None,
            error_key=(
                source.state.detail_key or "settings.models.oauth.error.generic"
                if failed
                else None
            ),
            expires_at_iso=None,
            credential_ref=(
                source.credential_ref
                if binding.channel == "hub"
                else None
            ),
            channel=binding.channel,
            retained_material_disposition=(
                RetainedMaterialDisposition.FLOW_SOURCE_REF
                if binding.channel == "hub"
                else RetainedMaterialDisposition.NONE
            ),
            retained_credential_ref=(
                source.credential_ref
                if binding.channel == "hub"
                else None
            ),
            application_failed=application_failed,
        )

    def _completed_reauth_result(
        self,
        binding: OAuthFlowBinding,
    ) -> dict | None:
        if not binding.completed:
            return None
        source = self._completed_oauth_source(binding)
        if source is None:
            raise ModelHubError("flow_not_found", status=404)
        return {
            "source": self._source_payload(source),
            "recovered": binding.recovered is True,
            "interrupted_pairs": list(binding.interrupted_pairs),
        }

    async def _mark_native_reauth_unavailable(
        self,
        source_id: str,
        *,
        status: Literal["needs_action", "error"],
    ) -> list[dict]:
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            source = self._source(config, source_id)
            source.models = [
                model
                for model in source.models
                if model.provenance == "manual" or model.retired
            ]
            source.account_label = None
            source.state = ModelHubSourceStateConfig(
                status=status,
                detail_key=(
                    "models.source.needs_action.oauth_expired"
                    if status == "needs_action"
                    else "models.source.error.unclassified"
                ),
            )
            unavailable = await self._read_unavailable_native_sources(config, reporting_reauth=True)
            await self._commit_synced(previous, config)
            return self._would_interrupt(config, unavailable=unavailable)

    async def _materialize_reauth(
        self,
        flow_id: str,
        binding: OAuthFlowBinding,
        flow: OAuthFlowState,
    ) -> dict:
        self._ensure_config_writable()
        if binding.source_id is None or binding.vendor is None:
            raise ModelHubError("flow_not_found", status=404)

        if binding.channel == "native_cli":
            try:
                source_status = self.native_oauth_adapter.completed_source_status(
                    flow_id
                )
            except KeyError:
                raise ModelHubError("flow_not_found", status=404) from None
            except Exception:
                interrupted_pairs = await self._mark_native_reauth_unavailable(
                    binding.source_id,
                    status="error",
                )
                raise ModelHubError(
                    "discovery_failed",
                    status=502,
                    data={"interrupted_pairs": interrupted_pairs},
                ) from None

            async with self._mutation_lock:
                binding = self._oauth_binding(flow_id)
                completed = self._completed_reauth_result(binding)
                if completed is not None:
                    return completed
                previous = self.store.load()
                config = self._clone_config(previous)
                source = self._source(config, binding.source_id)
                if not self._source_matches_binding(source, binding):
                    raise ModelHubError("flow_not_found", status=404)
                source.account_label = source_status.account_label
                if source_status.signed_in:
                    # Native OAuth has no Hub inference verification marker. Still rotate
                    # the grant identity so late native outcomes cannot reapply its pauses.
                    source.credential_generation = f"vp_{uuid.uuid4().hex}"
                    source.model_states = {}
                source.state = (
                    ModelHubSourceStateConfig(status="standby")
                    if source_status.signed_in
                    else ModelHubSourceStateConfig(
                        status="needs_action",
                        detail_key="models.source.needs_action.oauth_expired",
                    )
                )
                overrides = self._guess_native_models(source)
                # Check the staged state under the lock. No new cancellation point
                # between publishing that state and completing the flow.
                unavailable = await self._read_unavailable_native_sources(config, reporting_reauth=True)
                await self._commit_synced(previous, config)
                self._request_discovery_pass(max_age=None)
                self._record_reasoning_tier_overrides(source, overrides)
                interrupted_pairs = self._would_interrupt(config, unavailable=unavailable)
                self._complete_reauth_flow(
                    flow_id,
                    binding,
                    interrupted_pairs,
                )
                return {
                    "source": self._source_payload(source),
                    "recovered": binding.recovered is True,
                    "interrupted_pairs": interrupted_pairs,
                }

        if not flow.credential_ref:
            raise ModelHubError("flow_not_found", status=404)
        replacement_ref = flow.credential_ref
        async with self._mutation_lock:
            binding = self._oauth_binding(flow_id)
            completed = self._completed_reauth_result(binding)
            if completed is not None:
                return completed
            source: ModelHubSourceConfig | None = None
            old_credential_ref: str | None = None
            committed = False
            old_revocation_recorded = False
            reading_supply = False
            try:
                previous = self.store.load()
                config = self._clone_config(previous)
                source = self._source(config, binding.source_id)
                old_credential_ref = source.credential_ref
                if not self._source_matches_binding(source, binding):
                    raise ModelHubError("flow_not_found", status=404)
                manual = [
                    model
                    for model in source.models
                    if model.provenance == "manual"
                ]
                source.credential_ref = replacement_ref
                self._mark_source_unverified(source)
                discovered = await self._discover(source)
                overrides = self._apply_discovered_models(source, manual, discovered)
                source.state = ModelHubSourceStateConfig(status="standby")
                reading_supply = True
                unavailable = await self._read_unavailable_native_sources(config, reporting_reauth=True)
                reading_supply = False
                interrupted_pairs = self._would_interrupt(config, unavailable=unavailable)
                if (
                    old_credential_ref
                    and old_credential_ref != replacement_ref
                ):
                    self.revocations.add(source.id, old_credential_ref)
                    old_revocation_recorded = True
                await self._commit_synced(previous, config)
                committed = True
                self.quota.forget(source.id)
                await self.quota.flush_persisted()
                await run_owned_in_thread(record_listing, source, discovered)
                self._record_reasoning_tier_overrides(source, overrides)
                self._complete_reauth_flow(
                    flow_id,
                    binding,
                    interrupted_pairs,
                )
            except asyncio.CancelledError:
                if reading_supply:
                    # Only the report was abandoned. No revocation was staged;
                    # keep the successful flow available for the next status call.
                    raise
                committed = self._persisted_credential(
                    self.store.load(),
                    binding.source_id,
                    replacement_ref,
                )
                if not committed:
                    try:
                        if source is None:
                            await _rollback_credential_before_settling(
                                self,
                                binding.source_id,
                                replacement_ref,
                            )
                        elif replacement_ref == old_credential_ref:
                            await self._mark_same_handle_reauth_needs_action(source.id)
                        else:
                            await _rollback_replacement_before_settling(
                                self,
                                source.id,
                                replacement_ref,
                                old_credential_ref,
                                old_revocation_recorded=old_revocation_recorded,
                            )
                    finally:
                        try:
                            self.oauth_flows.forget(flow_id)
                        except OSError:
                            pass
                raise
            except Exception:
                if not committed:
                    try:
                        if source is None:
                            await _require_credential_cleanup(
                                self,
                                binding.source_id,
                                replacement_ref,
                            )
                        elif replacement_ref == old_credential_ref:
                            await self._mark_same_handle_reauth_needs_action(source.id)
                        else:
                            await self._rollback_replacement(
                                source.id,
                                replacement_ref,
                                old_credential_ref,
                                old_revocation_recorded=old_revocation_recorded,
                            )
                    finally:
                        try:
                            self.oauth_flows.forget(flow_id)
                        except OSError:
                            pass
                raise

            if old_credential_ref and old_credential_ref != replacement_ref:
                try:
                    await self._retire_credential(old_credential_ref, self.adapter.revoke_credential)
                except Exception:
                    pass
                else:
                    try:
                        self.revocations.remove(
                            binding.source_id,
                            old_credential_ref,
                        )
                    except OSError:
                        pass
            return {
                "source": self._source_payload(source),
                "recovered": binding.recovered is True,
                "interrupted_pairs": interrupted_pairs,
            }

    def _complete_reauth_flow(
        self,
        flow_id: str,
        binding: OAuthFlowBinding,
        interrupted_pairs: list[dict],
    ) -> None:
        try:
            self.oauth_flows.complete(
                flow_id,
                recovered=binding.recovered is True,
                interrupted_pairs=interrupted_pairs,
            )
        except KeyError:
            try:
                self.oauth_flows.remember(
                    flow_id,
                    binding.channel,
                    binding.source_id,
                    binding.vendor,
                    intent="reauth",
                    recovered=binding.recovered,
                )
                self.oauth_flows.complete(
                    flow_id,
                    recovered=binding.recovered is True,
                    interrupted_pairs=interrupted_pairs,
                )
            except (KeyError, OSError):
                pass
        except OSError:
            pass

    async def _fail_closed_hub_reauth(
        self,
        binding: OAuthFlowBinding,
        flow: OAuthFlowState,
        *,
        config: ModelHubConfig | None = None,
    ) -> ModelHubConfig:
        previous = self._clone_config(config or self.store.load())
        config = self._clone_config(previous)
        if binding.source_id is None:
            raise ModelHubError("flow_not_found", status=404)
        source = self._source(config, binding.source_id)
        if not self._source_matches_binding(source, binding):
            raise ModelHubError("flow_not_found", status=404)
        if (
            flow.retained_material_disposition == RetainedMaterialDisposition.FLOW_SOURCE_REF
            and flow.retained_credential_ref != source.credential_ref
        ):
            return previous
        source.models = [
            model
            for model in source.models
            if model.provenance == "manual" or model.retired
        ]
        source.state = ModelHubSourceStateConfig(
            status="needs_action",
            detail_key="models.source.needs_action.oauth_expired",
        )
        await self._commit_synced(
            previous,
            config,
            rollback_on_sync_failure=False,
            fence_test=source.id,
        )
        self.quota.forget(source.id)
        await self.quota.flush_persisted()
        return config

    async def _materialize_failed_hub_reauth(
        self,
        binding: OAuthFlowBinding,
        flow: OAuthFlowState,
        *,
        config: ModelHubConfig | None = None,
    ) -> ModelHubConfig | None:
        # A retry settles and retires its predecessor before admitting a new
        # flow. A late poll must neither prune supply nor repeat orphan cleanup:
        # the engine can already have reused the handle for the successor.
        if binding.source_id is None or self.oauth_flows.pending_reauth(binding.source_id) != (flow.flow_id, binding):
            return config
        disposition = flow.retained_material_disposition
        if disposition in {
            RetainedMaterialDisposition.NONE,
            RetainedMaterialDisposition.FOREIGN_SOURCE_REF,
        }:
            return config
        if disposition in {
            RetainedMaterialDisposition.FLOW_SOURCE_REF,
            RetainedMaterialDisposition.UNKNOWN,
        }:
            return await self._fail_closed_hub_reauth(
                binding,
                flow,
                config=config,
            )
        if disposition == RetainedMaterialDisposition.ORPHAN_REF:
            if (
                binding.source_id is None
                or flow.retained_credential_ref is None
            ):
                raise ModelHubError("engine_down", status=503)
            await self._cleanup_orphaned_hub_material(
                binding.source_id,
                flow.retained_credential_ref,
            )
            return config
        raise ModelHubError("engine_down", status=503)

    async def _materialize_failed_hub_flow(
        self,
        binding: OAuthFlowBinding,
        flow: OAuthFlowState,
        *,
        config: ModelHubConfig | None = None,
    ) -> ModelHubConfig | None:
        if binding.intent == "reauth":
            return await self._materialize_failed_hub_reauth(
                binding,
                flow,
                config=config,
            )
        if (
            flow.retained_material_disposition
            == RetainedMaterialDisposition.FLOW_SOURCE_REF
        ):
            if (
                binding.source_id is None
                or flow.retained_credential_ref is None
            ):
                raise ModelHubError("engine_down", status=503)
            # A delayed create poll may outlive successful materialization.
            # Never roll back a handle the saved Source now uses.
            if self._persisted_credential(config or self.store.load(), binding.source_id, flow.retained_credential_ref):
                return config
            await _require_credential_cleanup(
                self,
                binding.source_id,
                flow.retained_credential_ref,
            )
            return config
        if (
            flow.retained_material_disposition
            == RetainedMaterialDisposition.ORPHAN_REF
        ):
            if (
                binding.source_id is None
                or flow.retained_credential_ref is None
            ):
                raise ModelHubError("engine_down", status=503)
            await self._cleanup_orphaned_hub_material(
                binding.source_id,
                flow.retained_credential_ref,
            )
        return config

    async def _materialize_completed_oauth(
        self,
        flow_id: str,
        binding: OAuthFlowBinding,
        flow: OAuthFlowState,
    ) -> tuple[OAuthFlowState, dict | None]:
        if flow.state != "success":
            if (
                self._is_hub_unsuccessful_terminal(binding, flow)
                and binding.source_id is not None
            ):
                async with self._mutation_lock:
                    await self._materialize_failed_hub_flow(
                        binding,
                        flow,
                    )
            return flow, None
        if binding.source_id is None or binding.vendor is None:
            raise ModelHubError("flow_not_found", status=404)
        if binding.intent == "reauth":
            repair_result = await self._materialize_reauth(
                flow_id,
                binding,
                flow,
            )
            return flow, repair_result
        await self._create_oauth_source(
            [],
            display_name=seeded_source_name(binding.vendor),
            display_name_defaulted=True,
            billing="monthly",
            created_at=self.now().isoformat(),
            oauth_ref=flow_id,
            channel=binding.channel,
            vendor=binding.vendor,
            completed_flow=flow,
            idempotent=True,
        )
        completed = self._completed_oauth_flow(flow_id, binding)
        if completed is None:
            raise ModelHubError("flow_not_found", status=404)
        return completed, None

    async def _confirmed_subscription_expiry(
        self, source: ModelHubSourceConfig, *, confirm: bool = False, check_grant: bool = False,
    ) -> bool:
        if source.kind != "subscription" or source.supply_channel != "hub" or not source.credential_ref:
            return False
        if not confirm and source.manual_test_identity == identity_digest(source):
            return False  # A manual recovery supersedes an older grant mark.
        if (not confirm and not check_grant and source.state.detail_key == "models.source.needs_action.oauth_expired"
                and "blocked_at" in source.subscription_times):
            return True  # Ended without a refusal the engine can name: there is no mark, and only a renewal reopens it.
        if not confirm and not check_grant and (
            source.state.status != "needs_action" or source.state.detail_key != "models.source.needs_action.oauth_expired"
        ):
            return False
        # The same UI detail was shipped for inference rejections. Only a v8
        # confirmation for this identity changes its existing recovery rules.
        mark = getattr(self.adapter, "subscription_renewal_mark", None)
        return callable(mark) and await mark(
            source.id, source.vendor, source.credential_ref, identity_digest(source), confirm=confirm,
        )

    async def picker_registrations(self) -> RegisteredModels | None:
        reader = getattr(self.adapter, "registered_source_models", None)
        # Unknown is not an empty listing: retain the inventory until the engine
        # can report its current bindings. Do not start it or cache a snapshot.
        return await reader() if reader is not None else None

    async def read_sources(self, *, include_model_health: bool = False) -> list[dict]:
        if check := self._request_subscription_check():
            await asyncio.shield(check)
        self.request_inventory_refresh()
        return await asyncio.to_thread(
            self.list_sources, registered=await self.picker_registrations(), include_model_health=include_model_health,
        )

    def _request_subscription_check(self) -> asyncio.Task[None] | None:
        if self._runtime_resume_stopped or not callable(getattr(self.adapter, "subscription_sign_in_required", None)):
            return None
        if self._subscription_check is None or self._subscription_check.done():
            self._subscription_check = asyncio.create_task(
                self._reconcile_subscription_sign_in(), name="model-hub-subscription-inventory",
            )
        return self._subscription_check

    async def _reconcile_subscription_sign_in(self) -> None:
        try:
            sources = {
                s.id: s for s in (await asyncio.to_thread(self.store.load)).sources
                if s.kind == "subscription" and s.supply_channel == "hub" and s.credential_ref
            }
            if not sources:
                return
            # Never hold admission or the mutation lock over the local management GET.
            identities = {sid: source_identity(s) for sid, s in sources.items()}
            reports = await self.adapter.subscription_sign_in_required({
                sid: (s.vendor, s.credential_ref) for sid, s in sources.items()
            })
            self._ended_reports = {
                sid: (sources[sid], report) for sid, report in reports.items()
                if sid in sources and self._has_ended(report) and "blocked_at" not in sources[sid].subscription_times
            }
            for sid, report in reports.items():
                source = sources.get(sid)
                if source is None or not self._subscription_change(source, report):
                    continue
                async with self._mutation_lock:
                    config = await asyncio.to_thread(self.store.load)
                    current = next((s for s in config.sources if s.id == sid), None)
                    if (current is None or identities[sid] != source_identity(current)
                            or source.subscription_times != current.subscription_times
                            or not self._subscription_change(current, report)):
                        continue
                    if isinstance(report, SignInRequired) and not (
                        current.state.detail_key == "models.source.needs_action.oauth_expired" and "blocked_at" in current.subscription_times
                    ):
                        if not await self._confirmed_subscription_expiry(current, confirm=True):
                            continue
                        persisted = await self._write_source_blocker_locked(
                            config, current, backend="system", model_id=None, reason="credential_expired",
                            detail_key="models.source.needs_action.oauth_expired", renewal=report,
                        )
                        if persisted:
                            self._fence_source_attempts(current, self._mint_settlement_generation())
                    else:
                        await self._recover_subscription(config, current, report)
        except Exception:
            # This task also runs without a waiter. Never log a body, binding or exception text.
            self._ended_reports = {}
            logger.warning("Model Hub subscription inventory check failed")

    def _has_ended(self, report: SignInRequired | SubscriptionRecovery | None) -> bool:
        ends = report.access_token_expires_at if isinstance(report, SubscriptionRecovery) else None
        return ends is not None and ends <= self.now()

    async def _show_ended_sign_ins(self) -> None:
        """A sign-in that has ended, is not renewed and is refused by its provider says so, in the background round only.

        The engine renews one hours before it ends, used or not, and may fail without calling it refused. A provider that
        refuses an ended sign-in shows no more than that it can be reached. So the engine gets ten minutes from the first
        refusal, and every round in between must find it ended and refused again. No answer, a limit or a 403, which can
        mean the region, begins anew; so does a sleep, for some clocks go on meanwhile.
        """
        ended, awake = list(self._ended_reports.values()), time.monotonic()
        try:
            answers = await asyncio.gather(*(self._refuses_ended_sign_in(source) for source, _ in ended))
            refused, due = {}, []
            for (source, _), no in zip(ended, answers):
                if not no:
                    continue
                identity = source_identity(source)
                seen, since, last = self._refused_sign_ins.get(source.id, (None, awake, awake))
                if seen != identity or awake - last > 3 * _BACKGROUND_DISCOVERY_TICK.total_seconds():
                    since = awake
                refused[source.id] = (identity, since, awake)
                if awake - since >= _ENDED_SIGN_IN_GRACE_S:
                    due.append(source)
            self._refused_sign_ins = refused
            # One of them may have been renewed while another provider took its time.
            reports = await self.adapter.subscription_sign_in_required(
                {source.id: (source.vendor, source.credential_ref) for source in due}
            ) if due else {}
            for source in due:
                if self._has_ended(report := reports.get(source.id)):
                    await self._block_stalled_renewal(source, cast(SubscriptionRecovery, report))
        except Exception as exc:
            logger.warning("Model Hub ended sign-in check failed: %s", type(exc).__name__)

    async def _refuses_ended_sign_in(self, source: ModelHubSourceConfig) -> bool:
        try:
            await self.adapter.subscription_quota(source.id, source.vendor, cast(str, source.credential_ref))
        except SubscriptionQuotaError as error:
            return error.unauthorized
        except Exception as exc:
            logger.debug("Model Hub could not ask about an ended sign-in: %s", type(exc).__name__)
        return False

    async def _block_stalled_renewal(self, source: ModelHubSourceConfig, report: SubscriptionRecovery) -> None:
        """It shows like one the provider has refused, without the lasting mark: a renewal that comes after all reopens it."""
        logger.warning("Model Hub sign-in of %s has ended and is not renewed: %s", source.id, report.renewal_trouble or "no reason given")
        async with self._mutation_lock:
            config = await asyncio.to_thread(self.store.load)
            current = next((s for s in config.sources if s.id == source.id), None)
            if (current is None or source_identity(current) != source_identity(source)
                    or current.subscription_times != source.subscription_times):
                return  # Another sign-in, or it has answered meanwhile, as in a Test.
            if await self._write_source_blocker_locked(
                config, current, backend="system", model_id=None, reason="credential_expired",
                detail_key="models.source.needs_action.oauth_expired",
                renewal=SignInRequired(None, None, report.access_token_expires_at),
            ):
                self._fence_source_attempts(current, self._mint_settlement_generation())

    def _subscription_change(
        self, source: ModelHubSourceConfig, report: SignInRequired | SubscriptionRecovery,
    ) -> bool:
        times = source.subscription_times
        blocked = source.state.detail_key == "models.source.needs_action.oauth_expired"
        if isinstance(report, SignInRequired):
            # v8 timestamps completed answers, not starts. Apply the same ordering
            # whether we observed the refusal before the answer or alongside it.
            served = bool(
                not report.access_ended and report.inference_at and report.occurred_at
                and report.inference_at > report.occurred_at
            )
            if blocked and "blocked_at" in times:
                return bool(served and report.inference_at and report.inference_at > datetime.fromisoformat(times["blocked_at"]))
            if report.access_ended:
                return True
            if served:
                return False
            if source.manual_test_identity == identity_digest(source):
                proof = times.get("tested_at")
                if not proof:
                    return False  # An older release recorded the Test but not its time.
            else:
                proof = times.get("served_at")
            return not (report.occurred_at and proof and datetime.fromisoformat(proof) > report.occurred_at)
        if not blocked or "blocked_at" not in times:
            return False
        since = datetime.fromisoformat(times["blocked_at"])
        return bool(
            (report.renewed_at and report.renewed_at > since)
            or (report.inference_at and report.inference_at > since)
            or (report.access_token_expires_at and "expires_at" in times
                and report.access_token_expires_at > datetime.fromisoformat(times["expires_at"]))
        )

    async def _recover_subscription(
        self, config: ModelHubConfig, source: ModelHubSourceConfig, report: SignInRequired | SubscriptionRecovery,
    ) -> None:
        times = {"served_at": report.inference_at.isoformat()} if report.inference_at else {}
        ready = replace(source, state=ModelHubSourceStateConfig(status="standby"), subscription_times=times)
        if await self._save_runtime_config(config, self._replace_source(config, ready)):
            self._fence_source_attempts(source, self._mint_settlement_generation())
            await run_owned_in_thread(self._record_event, agent="system", kind="recover", model_id=None,
                                      reason="recovery", to_source=source.id, to_label=source.display_name, now=self.now())

    def list_sources(
        self, *, registered: RegisteredModels | None = None, include_model_health: bool = False,
    ) -> list[dict]:
        config = registered_picker_config(self.store.load(), registered)
        rows = [self._source_payload(source, config) for source in config.sources]
        if include_model_health:
            # CLI-only opt-in: the Web Source contract omits model_states. Never expose
            # the raw map, which can also contain targets outside the visible inventory.
            for source, row in zip(config.sources, rows):
                row["model_issues"] = [
                    {"model_id": model.id, **source.model_states[model.id].to_payload()}
                    for model in source.models if not model.retired and model.id in source.model_states
                ]
        return rows

    async def _search_free_check(
        self,
        source: ModelHubSourceConfig,
    ) -> Literal["pass", "balance", "limit", "invalid", "unknown"]:
        service = _search_service_for_source(source)
        checker = getattr(self.adapter, "check_search_credential", None)
        if service is None or not callable(checker) or not source.credential_ref:
            return "unknown"
        catalog = {"vendor": source.vendor, **service}
        try:
            result = await checker(source.credential_ref, catalog)
        except asyncio.CancelledError:
            raise
        except Exception:
            return "unknown"
        return _search_check_outcome(result)

    async def _create_search_source(
        self,
        *,
        vendor: str,
        display_name: str,
        display_name_defaulted: bool,
        client_nonce: str | None,
        key: str,
    ) -> dict:
        service = search_service(vendor, "search")
        if service is None or not service.get("tool_only"):
            raise ModelHubError("discovery_failed")
        source = ModelHubSourceConfig(
            id=_source_id(),
            kind="api_key",
            vendor=vendor,
            display_name=display_name,
            protocol="search",
            supply_channel="hub",
            billing="metered",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[],
            created_at=self.now().isoformat(),
            client_nonce=client_nonce,
            credential_ref="cred_preflight",
        )
        source = ModelHubSourceConfig.from_payload(source.to_payload())
        nonce_claimed = False
        release_nonce = True
        try:
            async with self._mutation_lock:
                if client_nonce is not None:
                    self._claim_source_create_nonce_locked(client_nonce)
                    nonce_claimed = True
                # Typed cleanup is engine-free; OAuth/generic intents remain
                # with model demand. Replaying alone is not admission proof.
                await self._require_api_key_cleanup_locked(self.store.load())
            credential_ref = await _acquire_credential_ref_with_cancellation_ownership(
                self,
                self.adapter.provision_credential(vendor, "search", key, None),
                source.id,
                rollback_operation="revoke_search_credential",
            )
            persisted = False
            try:
                source.credential_ref = credential_ref
                source.masked_credential = _mask_credential(key)
                outcome = await self._search_free_check(source)
                if outcome == "invalid":
                    raise ModelHubError(
                        "discovery_failed",
                        status=422,
                        detail="modelHub.errors.authentication_failed",
                    )
                if outcome in {"balance", "limit"}:
                    source.state = ModelHubSourceStateConfig(
                        status="needs_action",
                        detail_key=(
                            "models.source.needs_action.balance_exhausted"
                            if outcome == "balance"
                            else "models.source.needs_action.spend_limit_reached"
                        ),
                    )
                elif outcome == "unknown":
                    self._mark_source_unverified(source)
                else:
                    source.verification_pending = None
                source = ModelHubSourceConfig.from_payload(source.to_payload())
                async with self._mutation_lock:
                    await self._commit_new_source_locked(
                        source,
                        display_name_defaulted=display_name_defaulted,
                    )
                    persisted = True
                return self._source_creation_result(source.to_payload())
            except asyncio.CancelledError:
                persisted = self._persisted_credential(self.store.load(), source.id, credential_ref)
                if not persisted:
                    await _rollback_credential_before_settling(
                        self, source.id, credential_ref, operation="revoke_search_credential",
                    )
                raise
            except Exception:
                if not persisted:
                    await _rollback_credential_before_settling(
                        self, source.id, credential_ref, operation="revoke_search_credential",
                    )
                raise
        except CredentialCleanupUnsettledError:
            release_nonce = False
            raise
        finally:
            if nonce_claimed and release_nonce:
                self._source_create_nonces.discard(cast(str, client_nonce))

    async def create_source(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ModelHubError("discovery_failed")
        if set(payload) - {
            "kind",
            "vendor",
            "display_name",
            "base_url",
            "supply_channel",
            "billing",
            "models",
            "key",
            "oauth_flow_ref",
            "protocol",
            "client_nonce",
            "accept_unavailable_inventory",
            "save_unverified",
        }:
            raise ModelHubError("discovery_failed")
        forbidden = {
            "id",
            "credential_ref",
            "account_label",
            "masked_credential",
            "state",
            "usage",
            "created_at",
            "last_discovered_at",
        } & set(payload)
        if forbidden:
            raise ModelHubError("discovery_failed")
        kind = payload.get("kind")
        vendor = payload.get("vendor")
        try:
            vendor = normalize_model_hub_vendor_id(vendor)
        except ValueError:
            raise ModelHubError("discovery_failed") from None
        # A blank name is no name, so the Source starts with the vendor's seed.
        requested_name = payload.get("display_name")
        if isinstance(requested_name, str):
            requested_name = requested_name.strip()
        display_name_defaulted = not requested_name
        if kind not in {"subscription", "api_key"}:
            raise ModelHubError("discovery_failed")
        base_url = _validated_base_url(payload.get("base_url"))
        display_name = _validated_source_name(requested_name or seeded_source_name(vendor, base_url))
        channel = payload.get("supply_channel") or ("native_cli" if kind == "subscription" else "hub")
        if channel not in {"native_cli", "hub"} or (kind == "api_key" and channel != "hub"):
            raise ModelHubError("discovery_failed")
        if channel == "native_cli" and vendor not in _NATIVE_VENDOR_BACKENDS:
            raise ModelHubError("discovery_failed")
        billing = payload.get("billing") or ("monthly" if kind == "subscription" else "metered")
        models_payload = payload.get("models", [])
        if not isinstance(models_payload, list):
            raise ModelHubError("discovery_failed")
        if kind == "subscription" and base_url is not None:
            raise ModelHubError("discovery_failed")
        try:
            manual_models = [ModelHubModelConfig.from_payload(model) for model in models_payload]
            if any(
                model.provenance != "manual"
                or model.reasoning_efforts_source not in {None, "user"}
                # The same admission rule the manual-add surface applies. A source
                # may be created with its models inline, so these newly supplied
                # identities must be representable before any credential work.
                or canonical_model_id(model.id) is None
                or contains_credential_material(model.id)
                or contains_credential_material(model.display_name or "")
                for model in manual_models
            ):
                raise ValueError("Client-declared source models must use manual provenance")
        except (TypeError, ValueError):
            raise ModelHubError("discovery_failed") from None

        credential_value = payload.get("key")
        oauth_ref = payload.get("oauth_flow_ref")
        try:
            client_nonce = (
                validate_model_hub_source_client_nonce(payload.get("client_nonce"))
                if "client_nonce" in payload
                else None
            )
        except ValueError:
            raise ModelHubError("discovery_failed") from None
        if credential_value is not None:
            if not isinstance(credential_value, str):
                raise ModelHubError("discovery_failed")
            credential_value = credential_value.strip()
        if oauth_ref is not None and not isinstance(oauth_ref, str):
            raise ModelHubError("flow_not_found", status=404)
        if kind == "subscription" and credential_value is not None:
            raise ModelHubError("discovery_failed")
        if kind == "api_key" and oauth_ref is not None:
            raise ModelHubError("discovery_failed")
        if kind == "api_key" and not credential_value:
            raise ModelHubError("discovery_failed")
        if kind != "api_key" and client_nonce is not None:
            raise ModelHubError("discovery_failed")
        accept_unavailable_inventory = payload.get("accept_unavailable_inventory", False)
        save_unverified = payload.get("save_unverified", False)
        if (
            not isinstance(accept_unavailable_inventory, bool)
            or not isinstance(save_unverified, bool)
            or (
                kind != "api_key"
                and (
                    "protocol" in payload
                    or "accept_unavailable_inventory" in payload
                    or "save_unverified" in payload
                )
            )
        ):
            raise ModelHubError("discovery_failed")
        requested_protocol = (
            payload.get("protocol")
            if "protocol" in payload
            else pinned_api_key_protocol(vendor)
        )
        if kind == "api_key" and requested_protocol == "search":
            if (
                base_url is not None
                or billing != "metered"
                or manual_models
                or bool(payload.get("save_unverified"))
                or bool(payload.get("accept_unavailable_inventory"))
                or search_service(vendor, "search") is None
            ):
                raise ModelHubError("discovery_failed")
            return await self._create_search_source(
                vendor=vendor,
                display_name=display_name,
                display_name_defaulted=display_name_defaulted,
                client_nonce=client_nonce,
                key=cast(str, credential_value),
            )

        protocol_order: tuple[str, ...] | None = None
        if kind == "api_key":
            protocol_order = self._observation_protocols(vendor, payload)
            if save_unverified and len(protocol_order) != 1:
                raise ModelHubError("discovery_failed", detail="modelHub.errors.ambiguous_source")

        if oauth_ref:
            return self._source_creation_result(
                await self._create_oauth_source(
                    manual_models,
                    display_name=display_name,
                    display_name_defaulted=display_name_defaulted,
                    billing=cast(Literal["monthly", "metered"], billing),
                    created_at=self.now().isoformat(),
                    oauth_ref=oauth_ref,
                    channel=cast(Literal["native_cli", "hub"], channel),
                    vendor=vendor,
                )
            )
        if kind == "subscription":
            raise ModelHubError("flow_not_found", status=404)

        assert protocol_order is not None
        # Validate the complete client-controlled Source shape before nonce
        # state can mask a malformed request. Probe results replace only the
        # provisional protocol and server-derived model state below.
        try:
            source = ModelHubSourceConfig.from_payload(
                ModelHubSourceConfig(
                    id=_source_id(),
                    kind=kind,
                    vendor=vendor,
                    display_name=display_name,
                    protocol=cast(
                        Literal["anthropic", "openai_responses", "openai_chat", "google"],
                        protocol_order[0],
                    ),
                    base_url=base_url,
                    supply_channel=channel,
                    billing=billing,
                    state=ModelHubSourceStateConfig(status="standby"),
                    usage=ModelHubSourceUsageConfig(),
                    models=manual_models,
                    created_at=self.now().isoformat(),
                    client_nonce=client_nonce,
                    credential_ref="cred_preflight",
                ).to_payload()
            )
        except (TypeError, ValueError):
            raise ModelHubError("discovery_failed") from None

        nonce_claimed = False
        release_nonce = True
        try:
            if client_nonce is not None:
                async with self._mutation_lock:
                    self._claim_source_create_nonce_locked(client_nonce)
                    nonce_claimed = True
            if self.revocations.list():
                await self._ensure_engine_synced()
            observation_payload: dict[str, Any] = {
                "vendor": vendor,
                "base_url": base_url,
                "key": credential_value,
            }
            if "protocol" in payload:
                observation_payload["protocol"] = payload["protocol"]
            observation = (
                None if save_unverified
                else await self._require_proven_source_payload(observation_payload)
            )
            if (
                observation is not None
                and observation.discovery is ObservationDiscovery.FAILED
                and not accept_unavailable_inventory
            ):
                raise ModelHubError(
                    "discovery_failed",
                    status=422,
                    detail="modelHub.errors.inventory_unavailable",
                    data={"observation": self._observation_payload(observation)},
                )
            if observation is None:
                # The marker records that nothing upstream has accepted this
                # credential yet, so the first successful call can retire it.
                # An observation reaching here is authenticated -- the terminal
                # product admits no other `observed` -- and that acceptance is
                # what the marker was waiting for; keeping it on a Source the
                # user just watched verify would make it mean something else.
                # Only the explicit unverified save arrives with none.
                self._mark_source_unverified(source)
            if observation is not None:
                source.protocol = cast(
                    Literal["anthropic", "openai_responses", "openai_chat", "google"],
                    observation.protocol,
                )
            listing: Sequence[DiscoveredModel] | None = None
            if observation is not None and observation.discovery is ObservationDiscovery.SUCCEEDED:
                listing = observation.models
                self._apply_discovered_models(
                    source,
                    manual_models,
                    list(observation.models),
                    allow_empty=True,
                )
            else:
                catalog_efforts_by_model = bundled_catalog_wire_efforts_by_model()
                for model in source.models:
                    resolution = resolve_reasoning_tiers(
                        protocol=source.protocol,
                        model_id=model.id,
                        existing_efforts=model.reasoning_efforts,
                        existing_source=model.reasoning_efforts_source,
                        catalog_efforts_by_model=catalog_efforts_by_model,
                    )
                    model.reasoning_efforts = list(resolution.efforts)
                    model.reasoning_efforts_source = resolution.source
                if observation is not None:
                    source.state = ModelHubSourceStateConfig(
                        status="error",
                        detail_key="models.source.error.unclassified",
                    )

            if save_unverified and source.protocol != "search":
                # Reject before provisioning permanent custody. Public or failed
                # listings remain saveable; only the gated witness clears pending.
                discovered = await self._check_api_key_models(
                    source, secret=cast(str, credential_value),
                )
                if discovered is not None:
                    candidate = ModelHubSourceConfig.from_payload(source.to_payload())
                    try:
                        self._apply_discovered_models(
                            candidate, candidate.models, discovered, allow_empty=True,
                        )
                    except ModelHubError:
                        pass
                    else:
                        source, listing = candidate, discovered

            # AC-29 requires the canonical Source validator to run before any
            # permanent credential is provisioned. The placeholder is never saved.
            try:
                source = ModelHubSourceConfig.from_payload(source.to_payload())
            except (TypeError, ValueError):
                raise ModelHubError("discovery_failed") from None

            rollback_credential_ref = await (
                _acquire_credential_ref_with_cancellation_ownership(
                    self,
                    self.adapter.provision_credential(
                        vendor,
                        source.protocol,
                        cast(str, credential_value),
                        source.base_url,
                    ),
                    source.id,
                )
            )
            persisted = False
            try:
                source.credential_ref = rollback_credential_ref
                source.masked_credential = _mask_credential(cast(str, credential_value))
                if _search_service_for_source(source) is not None:
                    outcome = await self._search_free_check(source)
                    if outcome == "invalid":
                        raise ModelHubError(
                            "discovery_failed",
                            status=422,
                            detail="modelHub.errors.authentication_failed",
                        )
                    if outcome in {"balance", "limit"}:
                        source.verification_pending = None
                        source.state = ModelHubSourceStateConfig(
                            status="needs_action",
                            detail_key=(
                                "models.source.needs_action.balance_exhausted"
                                if outcome == "balance"
                                else "models.source.needs_action.spend_limit_reached"
                            ),
                        )
                    elif outcome == "pass":
                        source.verification_pending = None
                    elif outcome == "unknown" and source.protocol == "search":
                        self._mark_source_unverified(source)
                source = ModelHubSourceConfig.from_payload(source.to_payload())
                if save_unverified and source.protocol == "search":
                    # Search admission is separate from model-list witnessing.
                    candidate = ModelHubSourceConfig.from_payload(source.to_payload())
                    try:
                        discovered = await asyncio.wait_for(
                            self._discover(candidate), timeout=_SOURCE_DISCOVERY_TIMEOUT_SECONDS,
                        )
                        self._apply_discovered_models(
                            candidate, candidate.models, discovered, allow_empty=True,
                        )
                    except (ModelHubError, asyncio.TimeoutError):
                        pass
                    else:
                        source = candidate
                async with self._mutation_lock:
                    await self._commit_new_source_locked(source)
                    persisted = True
                    if listing is not None:
                        await run_owned_in_thread(record_context, source, listing)
                return self._source_creation_result(source.to_payload())
            except asyncio.CancelledError:
                persisted = self._persisted_credential(
                    self.store.load(),
                    source.id,
                    rollback_credential_ref,
                )
                if not persisted:
                    await _rollback_credential_before_settling(
                        self,
                        source.id,
                        rollback_credential_ref,
                    )
                raise
            except Exception:
                if not persisted:
                    await _rollback_credential_before_settling(
                        self,
                        source.id,
                        rollback_credential_ref,
                    )
                raise
        except CredentialCleanupUnsettledError:
            release_nonce = False
            raise
        finally:
            if nonce_claimed and release_nonce:
                self._source_create_nonces.discard(cast(str, client_nonce))

    async def _replace_search_credential_locked(
        self,
        previous: ModelHubConfig,
        config: ModelHubConfig,
        source: ModelHubSourceConfig,
        key: str,
    ) -> dict:
        service = _require_search_service_for_source(source)
        old_credential_ref = source.credential_ref
        if not old_credential_ref:
            raise ModelHubError("discovery_failed")
        await self._require_api_key_cleanup_locked(previous)
        committed = False
        old_revocation_recorded = False
        replacement_ref = await _acquire_credential_ref_with_cancellation_ownership(
            self,
            self.adapter.provision_credential(
                source.vendor,
                "search",
                key,
                None,
            ),
            source.id,
            rollback_operation="revoke_search_credential",
        )
        try:
            source.credential_ref = replacement_ref
            source.masked_credential = _mask_credential(key)
            self._mark_source_unverified(source)
            has_free_check = isinstance(service.get("free_check"), Mapping)
            outcome = await self._search_free_check(source)
            if has_free_check and outcome == "unknown":
                raise ModelHubError(
                    "discovery_failed",
                    status=502,
                    detail="modelHub.errors.credential_replacement_unverified",
                )
            if outcome == "invalid":
                raise ModelHubError(
                    "discovery_failed",
                    status=422,
                    detail="modelHub.errors.authentication_failed",
                )
            if outcome != "unknown":
                source.verification_pending = None
            source.state = ModelHubSourceStateConfig(status="standby")
            if outcome in {"balance", "limit"}:
                source.state = ModelHubSourceStateConfig(
                    status="needs_action",
                    detail_key=(
                        "models.source.needs_action.balance_exhausted"
                        if outcome == "balance"
                        else "models.source.needs_action.spend_limit_reached"
                    ),
                )
            if old_credential_ref != replacement_ref:
                self.revocations.add(
                    source.id,
                    old_credential_ref,
                    operation="revoke_search_credential",
                )
                old_revocation_recorded = True

            await self._commit_synced(previous, config)
            committed = True
        except asyncio.CancelledError:
            committed = self._persisted_credential(self.store.load(), source.id, replacement_ref)
            if not committed:
                await _rollback_replacement_before_settling(
                    self, source.id, replacement_ref, old_credential_ref,
                    old_revocation_recorded=old_revocation_recorded,
                )
            raise
        except Exception:
            if not committed:
                await _rollback_replacement_before_settling(
                    self, source.id, replacement_ref, old_credential_ref,
                    old_revocation_recorded=old_revocation_recorded,
                )
            raise
        finally:
            # Persistence, not request success, retires the old trial. This
            # also covers cancellation after the shielded config write landed.
            if self._persisted_credential(self.store.load(), source.id, replacement_ref):
                self._drop_search_reenable_trial(source.id)
        if old_credential_ref != replacement_ref:
            try:
                await self._retire_credential(old_credential_ref, self.adapter.revoke_search_credential)
            except Exception:
                pass
            else:
                try:
                    self.revocations.remove(source.id, old_credential_ref)
                except OSError:
                    pass
        return {"source": self._source_payload(source), "removed_hops": [], "interrupted": []}

    async def replace_credential(self, source_id: str, payload: object) -> dict:
        if (
            not isinstance(payload, dict)
            or set(payload)
            - {"key", "force", "would_remove_hops", "would_interrupt"}
            or set(payload) < {"key"}
            or not isinstance(payload.get("key"), str)
            or not str(payload["key"]).strip()
            or (
                "force" in payload
                and not isinstance(payload.get("force"), bool)
            )
        ):
            raise ModelHubError("discovery_failed")

        key = str(payload["key"]).strip()
        force = payload.get("force") is True
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            source = self._source(config, source_id)
            if (
                source.kind != "api_key"
                or source.supply_channel != "hub"
                or not source.credential_ref
            ):
                raise ModelHubError("discovery_failed")
            if source.protocol == "search":
                return await self._replace_search_credential_locked(
                    previous,
                    config,
                    source,
                    key,
                )
            if _search_service_for_source(source) is not None:
                self._drop_search_reenable_trial(source.id)

            old_credential_ref = source.credential_ref
            auth_scheme = await self._engine_call(
                self.adapter.credential_auth_scheme(old_credential_ref)
            )
            replacement_ref = await self._engine_call(
                self.adapter.provision_credential(
                    source.vendor,
                    source.protocol,
                    key,
                    source.base_url,
                    **({"auth_scheme": auth_scheme} if auth_scheme is not None else {}),
                )
            )
            committed = False
            old_revocation_recorded = False
            try:
                source.credential_ref = replacement_ref
                self._mark_source_unverified(source)
                source.masked_credential = _mask_credential(key)
                search_balance = False
                if _search_service_for_source(source) is not None:
                    outcome = await self._search_free_check(source)
                    if outcome == "invalid":
                        raise ModelHubError(
                            "discovery_failed",
                            status=422,
                            detail="modelHub.errors.authentication_failed",
                        )
                    source.verification_pending = None
                    if outcome in {"balance", "limit"}:
                        search_balance = True
                        source.state = ModelHubSourceStateConfig(
                            status="needs_action",
                            detail_key=(
                                "models.source.needs_action.balance_exhausted"
                                if outcome == "balance"
                                else "models.source.needs_action.spend_limit_reached"
                            ),
                        )
                    elif outcome == "unknown":
                        self._mark_source_unverified(source)
                discovered = (
                    [DiscoveredModel(id=model.id) for model in source.models if not model.retired]
                    if search_balance
                    else await self._check_api_key_models(source)
                )
                if old_credential_ref != replacement_ref:
                    if any(
                        pending.source_id == source.id
                        and pending.credential_ref == old_credential_ref
                        and pending.operation == "revoke_credential"
                        for pending in self.revocations.list()
                    ):
                        # Replay also discards intents for the current active
                        # ref. Do that here for a pre-upgrade generic intent:
                        # syncing the damaged old credential is not required
                        # to establish that it is still the committed ref.
                        self.revocations.remove(source.id, old_credential_ref)
                    self.revocations.add(
                        source.id, old_credential_ref, operation="revoke_api_key_credential",
                    )
                    old_revocation_recorded = True
                if search_balance:
                    removed_hops, interrupted = await self._guard_inventory_mutation(
                        previous,
                        config,
                        source.id,
                        force=force,
                        confirmed_remove_hops=payload.get("would_remove_hops"),
                        confirmed_interruptions=payload.get("would_interrupt"),
                    )
                    await self._commit_synced(previous, config)
                else:
                    removed_hops, interrupted = await self._finalize_source_discovery(
                        previous,
                        config,
                        source,
                        discovered,
                        force=force,
                        confirmed_remove_hops=payload.get("would_remove_hops"),
                        confirmed_interruptions=payload.get("would_interrupt"),
                    )
                committed = True
            except asyncio.CancelledError:
                committed = self._persisted_credential(
                    self.store.load(),
                    source.id,
                    replacement_ref,
                )
                if not committed:
                    await _rollback_replacement_before_settling(
                        self,
                        source.id,
                        replacement_ref,
                        old_credential_ref,
                        old_revocation_recorded=old_revocation_recorded,
                    )
                raise
            except Exception:
                if not committed:
                    await self._rollback_replacement(
                        source.id,
                        replacement_ref,
                        old_credential_ref,
                        old_revocation_recorded=old_revocation_recorded,
                    )
                raise

            if old_credential_ref != replacement_ref:
                try:
                    await self._retire_credential(old_credential_ref, self.adapter.revoke_api_key_credential)
                except Exception:
                    pass
                else:
                    try:
                        self.revocations.remove(source.id, old_credential_ref)
                    except OSError:
                        pass
            return {
                "source": self._source_payload(source),
                "removed_hops": removed_hops,
                "interrupted": interrupted,
            }

    async def patch_source(self, source_id: str, payload: dict) -> dict:
        if (
            not isinstance(payload, dict)
            or set(payload)
            - {
                "display_name",
                "base_url",
                "force",
                "would_remove_hops",
                "would_interrupt",
            }
            or ("force" in payload and not isinstance(payload["force"], bool))
        ):
            raise ModelHubError("discovery_failed")
        base_url = _validated_base_url(payload.get("base_url")) if "base_url" in payload else None
        force = payload.get("force") is True
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            source = self._source(config, source_id)
            if source.protocol == "search":
                _require_search_service_for_source(source)
            removed_hops: list[dict] = []
            interrupted: list[dict] = []
            if "display_name" in payload:
                source.display_name = _validated_source_name(payload["display_name"])
            base_url_changed = (
                "base_url" in payload and source.base_url != base_url
            )
            if base_url_changed:
                if (
                    source.kind != "api_key"
                    or source.protocol == "search"
                    or source.supply_channel != "hub"
                    or not source.credential_ref
                ):
                    raise ModelHubError("discovery_failed")
                old_credential_ref = source.credential_ref
                replacement_ref = await (
                    _acquire_credential_ref_with_cancellation_ownership(
                        self,
                        self.adapter.retarget_api_key_credential(
                            old_credential_ref,
                            source.vendor,
                            source.protocol,
                            base_url,
                        ),
                        source.id,
                    )
                )
                committed = False
                old_revocation_recorded = False
                try:
                    source.credential_ref = replacement_ref
                    self._mark_source_unverified(source)
                    source.base_url = base_url
                    discovered = await self._check_api_key_models(source)
                    self.revocations.add(source.id, old_credential_ref)
                    old_revocation_recorded = True
                    removed_hops, interrupted = await self._finalize_source_discovery(
                        previous,
                        config,
                        source,
                        discovered,
                        force=force,
                        confirmed_remove_hops=payload.get("would_remove_hops"),
                        confirmed_interruptions=payload.get("would_interrupt"),
                    )
                    committed = True
                except asyncio.CancelledError:
                    committed = self._persisted_credential(
                        self.store.load(),
                        source.id,
                        replacement_ref,
                    )
                    if not committed:
                        await _rollback_replacement_before_settling(
                            self,
                            source.id,
                            replacement_ref,
                            old_credential_ref,
                            old_revocation_recorded=old_revocation_recorded,
                        )
                    raise
                except Exception:
                    if not committed:
                        await self._rollback_replacement(
                            source.id,
                            replacement_ref,
                            old_credential_ref,
                            old_revocation_recorded=old_revocation_recorded,
                        )
                    raise

                try:
                    await self._retire_credential(old_credential_ref, self.adapter.revoke_credential)
                except Exception:
                    pass
                else:
                    try:
                        self.revocations.remove(source.id, old_credential_ref)
                    except OSError:
                        pass
            else:
                await self._commit_synced(previous, config)
            return {
                "source": self._source_payload(source),
                "removed_hops": removed_hops,
                "interrupted": interrupted,
            }

    async def _reenable_search_service(self, source_id: str, payload: object) -> dict:
        """One shared free check, or one fail-closed trial, fenced against later attempts and identity changes."""
        if payload not in (None, {}):
            raise ModelHubError("invalid_parameter", status=400)
        async with self._mutation_lock:
            joined = self._search_reenable_checks.get(source_id)
            if joined is None:
                source = self._source(await asyncio.to_thread(self.store.load), source_id)
                catalog = _require_search_service_for_source(source)
                if source.protocol != "search" or source.state.status != "needs_action" or source.state.detail_key not in {
                    "models.source.needs_action.balance_exhausted", "models.source.needs_action.spend_limit_reached",
                }:
                    raise ModelHubError("discovery_failed")
                if self.search_reenable_trial_pending(source_id):
                    return {"source": await asyncio.to_thread(self._source_payload, source), "removed_hops": [], "interrupted": [], "trial_armed": True}
                generation = self._reserve_settlement_generation(source_id, source=source)
                self._service_cooldowns.advance(source, catalog["service_id"], clear=True)
                check = catalog.get("free_check")
                needed = "balance" if source.state.detail_key.endswith("balance_exhausted") else "limit"
                if not isinstance(check, Mapping) or not check.get(needed):
                    self._search_reenable_trials.add(source_id)
                    self._search_trial_identities[source_id] = source_identity(source)
                    self._search_trial_epochs[source_id] = self._search_trial_epochs.get(source_id, 0) + 1
                    return {"source": await asyncio.to_thread(self._source_payload, source), "removed_hops": [], "interrupted": [], "trial_armed": True}

                async def checked() -> dict:
                    try:
                        outcome = await self._search_free_check(source)
                        async with self._mutation_lock:
                            previous = await asyncio.to_thread(self.store.load)
                            current = next((s for s in previous.sources if s.id == source_id), None)
                            if current is None:
                                raise ModelHubError("source_not_found", status=404)
                            if source_identity(current) == source_identity(source) and self._settlement_current(current, generation):
                                config = await asyncio.to_thread(self._clone_config, previous)
                                updated = self._source(config, source_id)
                                if outcome in {"pass", "balance", "limit"}:
                                    updated.verification_pending = None
                                detail = {
                                    "invalid": "credential_revoked", "balance": "balance_exhausted", "limit": "spend_limit_reached",
                                }.get(outcome)
                                if outcome == "pass":
                                    updated.state = ModelHubSourceStateConfig(status="standby")
                                elif detail:
                                    updated.state = ModelHubSourceStateConfig(status="needs_action", detail_key=f"models.source.needs_action.{detail}")
                                if updated != current:
                                    await self._save_runtime_config(previous, config)
                                    current = self._source(await asyncio.to_thread(self.store.load), source_id)
                            return {"source": await asyncio.to_thread(self._source_payload, current), "removed_hops": [], "interrupted": [], "trial_armed": False}
                    finally:
                        if self._search_reenable_checks.get(source_id) is asyncio.current_task():
                            self._search_reenable_checks.pop(source_id, None)

                joined = asyncio.create_task(checked())
                self._search_reenable_checks[source_id] = joined
        return await asyncio.shield(joined)

    async def reenable_search_source(self, source_id: str, payload: object = None) -> dict:
        if hosted_tools_module.SEARCH_SERVICES_ACTIVE:
            return await self._reenable_search_service(source_id, payload)
        if payload not in (None, {}):
            raise ModelHubError("discovery_failed")
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            source = self._source(config, source_id)
            if source.protocol != "search" or source.kind != "api_key":
                raise ModelHubError("discovery_failed")
            service = _require_search_service_for_source(source)
            if source.state.status != "needs_action" or source.state.detail_key not in {
                "models.source.needs_action.balance_exhausted",
                "models.source.needs_action.spend_limit_reached",
            }:
                raise ModelHubError("discovery_failed")
            if self.search_reenable_trial_pending(source.id):
                return {
                    "source": self._source_payload(source, config),
                    "removed_hops": [],
                    "interrupted": [],
                    "trial_armed": True,
                }
            trial_armed = False
            has_free_check = isinstance(service.get("free_check"), Mapping)
            if not has_free_check:
                self._search_reenable_trials.add(source.id)
                trial_armed = True
            else:
                outcome = await self._search_free_check(source)
                if outcome in {"pass", "balance", "limit"}:
                    source.verification_pending = None
                if outcome == "pass":
                    source.state = ModelHubSourceStateConfig(status="standby")
                    self._drop_search_reenable_trial(source.id)
                elif outcome == "invalid":
                    source.state = ModelHubSourceStateConfig(
                        status="needs_action",
                        detail_key="models.source.needs_action.credential_revoked",
                    )
                    self._drop_search_reenable_trial(source.id)
                elif outcome == "balance":
                    source.state = ModelHubSourceStateConfig(
                        status="needs_action",
                        detail_key="models.source.needs_action.balance_exhausted",
                    )
                    self._drop_search_reenable_trial(source.id)
                elif outcome == "limit":
                    source.state = ModelHubSourceStateConfig(
                        status="needs_action",
                        detail_key="models.source.needs_action.spend_limit_reached",
                    )
                    self._drop_search_reenable_trial(source.id)
                else:
                    self._drop_search_reenable_trial(source.id)
            if source.state.status != "needs_action" or not trial_armed:
                await self._commit_synced(previous, config)
            return {
                "source": self._source_payload(source),
                "removed_hops": [],
                "interrupted": [],
                "trial_armed": trial_armed,
            }

    def _protected_menu_models(
        self,
        config: ModelHubConfig,
        backend: BackendName,
    ) -> dict[str, list[str]]:
        agent = config.agents[backend]
        if agent.mode != "hub":
            return {}

        protected: dict[str, list[str]] = {}

        def add(model_id: object, named_agent: str | None = None) -> None:
            normalized = str(model_id or "").strip()
            if not normalized:
                return
            names = protected.setdefault(normalized, [])
            if named_agent is not None and named_agent not in names:
                names.append(named_agent)

        if self.named_agents_override is not None:
            for name, pinned_model in self.named_agents_override(backend):
                add(
                    self._menu_model_for_selection(agent, str(pinned_model or "").strip()),
                    name,
                )
        for model in agent.models:
            add(model.id)
        for model_id, route in agent.routes.items():
            if normalized_model_hub_override(route) is not None:
                add(model_id)
        return protected

    def _removed_agent_models(
        self,
        previous: ModelHubConfig,
        updated: ModelHubConfig,
        backend: BackendName,
        removed_model_ids: set[str],
    ) -> list[dict]:
        """The Agents a model-list removal stops, as supply gaps.

        An Agent is affected only when the row its selection names before the
        save is removed. If its selection then names no surviving row, the
        removal stops it whatever supply the row had, and the gap carries the
        removed row's id. An OpenCode selection can still name a surviving row
        (``openai/foo`` falls back to ``foo``); it is stopped only when that row
        has no runnable hop, and the gap carries the row it now runs on. Both
        lists are matched the way the turn path matches them.
        """

        before = previous.agents[backend]
        after = updated.agents[backend]
        if not removed_model_ids or before.mode != "hub" or self.named_agents_override is None:
            return []
        # Only OpenCode can remap a removed selection to a surviving row.
        # No native CLI is eligible for OpenCode.
        live_recovery = self.recovery_annotations(updated)
        surviving_ids = {model.id for model in after.models}
        agents_by_model: dict[str, set[str]] = {}
        for name, selected in self.named_agents_override(backend):
            selected = str(selected or "").strip()
            if self._menu_model_for_selection(before, selected) not in removed_model_ids:
                continue
            model_id = self._menu_model_for_selection(after, selected)
            if model_id in surviving_ids and resolve_model_hub_turn(
                updated,
                backend,
                model_id,
                now=self.now(),
                live_recovery=live_recovery,
            ).candidates:
                continue
            if model_id not in surviving_ids:
                model_id = self._menu_model_for_selection(before, selected)
            agents_by_model.setdefault(model_id, set()).add(name)
        return [
            {"backend": backend, "model_id": model_id, "agents": sorted(names)}
            for model_id, names in sorted(agents_by_model.items())
        ]

    def _would_interrupt(
        self,
        config: ModelHubConfig,
        *,
        unavailable: frozenset[str],
        include_unconfigured: bool = False,
    ) -> list[dict]:
        gaps: list[dict] = []
        for backend_name in MODEL_HUB_BACKENDS:
            backend = cast(BackendName, backend_name)
            protected = self._protected_menu_models(config, backend)
            for model_id, agents in protected.items():
                resolution = resolve_model_hub_turn(
                    config,
                    backend,
                    model_id,
                    now=self.now(),
                    unavailable_source_ids=unavailable,
                    live_recovery=self.recovery_annotations(config),
                )
                if resolution.candidates:
                    continue
                if not include_unconfigured and not agents and not resolution.inspected_hops:
                    continue
                gaps.append(
                    {
                        "backend": backend,
                        "model_id": model_id,
                        "agents": agents,
                    }
                )
        return gaps

    def _introduced_interruptions(
        self,
        previous: ModelHubConfig,
        updated: ModelHubConfig,
        unavailable: frozenset[str],
    ) -> list[dict]:
        # These edits can remove a native Source but don't replace its grant.
        # Compare both views with the same reading, also used for the reply.
        baseline = {
            (item["backend"], item["model_id"])
            for item in self._would_interrupt(previous, include_unconfigured=True, unavailable=unavailable)
        }
        return [
            item
            for item in self._would_interrupt(
                updated, include_unconfigured=True, unavailable=unavailable,
            )
            if (item["backend"], item["model_id"]) not in baseline
        ]

    def _effective_hop_refs(self, config: ModelHubConfig, backend: str | None = None) -> list[dict]:
        refs: list[dict] = []
        for backend_name in MODEL_HUB_BACKENDS:
            if backend is not None and backend_name != backend:
                continue
            agent = config.agents[backend_name]
            model_ids = dict.fromkeys((
                *self._agent_model_ids(agent, self._requested_model(agent)),
                *self._protected_menu_models(config, cast(BackendName, backend_name)),
            ))
            for model_id in model_ids:
                route = effective_model_route(config, cast(BackendName, backend_name), model_id)
                refs.extend(
                    {
                        "backend": backend_name,
                        "menu_model": model_id,
                        "source_id": hop.source_id,
                        "model_id": hop.model_id,
                        "position": position,
                    }
                    for position, hop in enumerate(route.manual_override.hops if route.manual_override else route.hops, start=1)
                )
        return refs

    def _removed_effective_hops(
        self,
        previous: ModelHubConfig,
        updated: ModelHubConfig,
        *,
        backend: str | None = None,
        model_id: str | None = None,
    ) -> list[dict]:
        def identity(item: dict) -> tuple[str, str, str, str]:
            return item["backend"], item["menu_model"], item["source_id"], item["model_id"]

        remaining = {identity(item) for item in self._effective_hop_refs(updated, backend)}
        return [
            item for item in self._effective_hop_refs(previous, backend)
            if (model_id is None or item["menu_model"] == model_id) and identity(item) not in remaining
        ]

    def _invalidated_route_hops(
        self,
        config: ModelHubConfig,
        source_id: str,
    ) -> list[dict]:
        source = next((s for s in config.sources if s.id == source_id), None)
        return [
            {
                "backend": backend,
                "menu_model": menu_model,
                "source_id": source_id,
                "model_id": hop.model_id,
                "position": position,
            }
            for backend in MODEL_HUB_BACKENDS
            for menu_model, route in config.agents[backend].routes.items()
            for position, hop in enumerate(route.hops, start=1)
            if hop.source_id == source_id
            and not (source and hop.model_id in relay_families(source, backend))
            # Unsupported inventory precedes (and never depends on) CLI readiness.
            and inspect_exact_hop(
                config,
                cast(BackendName, backend),
                menu_model,
                hop,
                now=self.now(),
            ).reason
            == "model_unsupported"
        ]

    @staticmethod
    def _prune_invalidated_route_hops(
        config: ModelHubConfig,
        invalidated_hops: list[dict],
    ) -> None:
        identities = {
            (
                item["backend"],
                item["menu_model"],
                item["source_id"],
                item["model_id"],
            )
            for item in invalidated_hops
        }
        for backend in MODEL_HUB_BACKENDS:
            agent = config.agents[backend]
            for menu_model, route in list(agent.routes.items()):
                route.hops = tuple(
                    hop
                    for hop in route.hops
                    if (backend, menu_model, hop.source_id, hop.model_id)
                    not in identities
                )
                if normalized_model_hub_override(route) is None:
                    agent.routes.pop(menu_model)

    def _inventory_removed_hops(
        self,
        previous: ModelHubConfig,
        updated: ModelHubConfig,
    ) -> list[dict]:
        # Inventory re-targets an inherited hop on a Source that still serves the
        # same row, which is not a removal: a Claude family alias follows the
        # newest member its Source lists. Literal matching inherits only the
        # row's own id, so no other inherited hop can move this way.
        removed = self._removed_effective_hops(previous, updated)
        serving = {
            (item["backend"], item["menu_model"], item["source_id"])
            for item in (self._effective_hop_refs(updated) if removed else ())
        }

        def moved_supply(item: dict) -> bool:
            backend, menu_model = cast(BackendName, item["backend"]), item["menu_model"]
            origins = (
                effective_model_route(previous, backend, menu_model).route_origin,
                effective_model_route(updated, backend, menu_model).route_origin,
            )
            return "manual" in origins or (backend, menu_model, item["source_id"]) not in serving

        return [item for item in removed if moved_supply(item)]

    async def _guard_inventory_mutation(
        self,
        previous: ModelHubConfig,
        updated: ModelHubConfig,
        source_id: str,
        *,
        force: bool,
        confirmed_remove_hops: object,
        confirmed_interruptions: object,
    ) -> tuple[list[dict], list[dict]]:
        invalidated = self._invalidated_route_hops(updated, source_id)
        self._prune_invalidated_route_hops(updated, invalidated)
        # Keep explicit invalidations and newly introduced supply gaps guarded below.
        would_remove_hops = self._inventory_removed_hops(previous, updated)
        would_remove_hops.extend(item for item in invalidated if item not in would_remove_hops)
        unavailable = await self._read_unavailable_native_sources(previous, required=True)
        would_interrupt = self._introduced_interruptions(previous, updated, unavailable)
        self._require_guard_plan(
            force=force,
            confirmed_remove_hops=confirmed_remove_hops,
            confirmed_interruptions=confirmed_interruptions,
            would_remove_hops=would_remove_hops,
            would_interrupt=would_interrupt,
            error=(
                "source_model_in_route_chain"
                if would_remove_hops
                else "source_last_supplier"
            ),
        )
        return would_remove_hops, would_interrupt

    @staticmethod
    def _require_guard_plan(
        *,
        force: bool,
        confirmed_remove_hops: object,
        confirmed_interruptions: object,
        would_remove_hops: list[dict],
        would_interrupt: list[dict],
        error: str,
    ) -> None:
        if not (would_remove_hops or would_interrupt):
            return
        if (
            force
            and _same_json_value(confirmed_remove_hops, would_remove_hops)
            and _same_json_value(confirmed_interruptions, would_interrupt)
        ):
            return
        raise ModelHubError(
            error,
            status=409,
            data={
                "would_remove_hops": would_remove_hops,
                "would_interrupt": would_interrupt,
            },
        )

    async def delete_source(
        self,
        source_id: str,
        *,
        force: bool = False,
        confirmed_remove_hops: object = None,
        confirmed_interruptions: object = None,
    ) -> dict:
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            source = self._source(config, source_id)
            removed_hops = [item for item in self._effective_hop_refs(previous) if item["source_id"] == source_id]
            config.sources = [item for item in config.sources if item.id != source_id]
            if source.protocol == "search":
                _maintain_search_service_order(config, source_id, add=False)
            for agent in config.agents.values():
                agent.sources.order = [item for item in agent.sources.order if item != source_id]
                for model_id, route in list(agent.routes.items()):
                    route.hops = tuple(hop for hop in route.hops if hop.source_id != source_id)
                    if normalized_model_hub_override(route) is None:
                        agent.routes.pop(model_id)
            unavailable = await self._read_unavailable_native_sources(previous, required=True)
            would_interrupt = self._introduced_interruptions(previous, config, unavailable)
            self._require_guard_plan(
                force=force,
                confirmed_remove_hops=confirmed_remove_hops,
                confirmed_interruptions=confirmed_interruptions,
                would_remove_hops=removed_hops,
                would_interrupt=would_interrupt,
                error=(
                    "source_in_route_chain"
                    if removed_hops
                    else "source_last_supplier"
                ),
            )
            if source.credential_ref:
                self.revocations.add(
                    source.id,
                    source.credential_ref,
                    operation=("revoke_search_credential" if source.protocol == "search" else "revoke_credential"),
                )
            try:
                await self._commit_synced(previous, config)
            except Exception:
                if source.credential_ref:
                    self.revocations.remove(source.id, source.credential_ref)
                raise
            finally:
                if not any(item.id == source_id for item in self.store.load().sources):
                    self._drop_search_reenable_trial(source_id)
                    self.quota.forget(source_id)
            await self.quota.flush_persisted()
            try:
                if source.credential_ref:
                    revoke = self._retire_credential(
                        source.credential_ref,
                        self.adapter.revoke_search_credential if source.protocol == "search" else self.adapter.revoke_credential,
                    )
                    await self._engine_call(revoke)
            except ModelHubError:
                if source.protocol == "search":
                    # The config deletion is already durable. A search Source
                    # has no engine binding to restore, and the journal must
                    # survive any partial credential retirement for replay.
                    raise
                restored = False
                try:
                    await self._save_config(previous)
                    restored = True
                    self._engine_synced = False
                    await self._sync_sources(previous)
                    self._engine_synced = True
                finally:
                    if restored:
                        self.revocations.remove(
                            source.id,
                            source.credential_ref,
                        )
                raise
            if source.credential_ref:
                self.revocations.remove(source.id, source.credential_ref)
            await run_owned_in_thread(record_context, source, ())
            return {"removed_hops": removed_hops, "interrupted": would_interrupt}

    async def refresh_source(
        self,
        source_id: str,
        *,
        force: bool = False,
        confirmed_remove_hops: object = None,
        confirmed_interruptions: object = None,
    ) -> dict:
        if (asked := self._source(self.store.load(), source_id)).supply_channel == "native_cli":
            await self._refresh_native_source(asked)
            source = self._source_payload(self._source(self.store.load(), source_id))
            return {"source": source, "removed_hops": [], "interrupted": []}
        if self.store.load().vibey_supply_pending:
            await asyncio.to_thread(self._ensure_models_dev_copy)
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            source = self._source(config, source_id)
            if source.protocol == "search":
                raise ModelHubError("discovery_failed")
            try:
                model_ids = await self._discover(source)
                removed_hops, would_interrupt = await self._finalize_source_discovery(
                    previous,
                    config,
                    source,
                    model_ids,
                    force=force,
                    confirmed_remove_hops=confirmed_remove_hops,
                    confirmed_interruptions=confirmed_interruptions,
                )
            except ModelHubError as exc:
                if (exc.code != "discovery_failed" or source.state.detail_key == _REVOKED_DETAIL
                        or await self._confirmed_subscription_expiry(source)):
                    raise
                # A transport failure while checking a never-verified API key (for example
                # while the machine is offline) is not a verdict against the key: leave it
                # standby/unverified so a later check can run once online. Keys that were
                # already verified, or checks that got an upstream HTTP status, keep
                # existing behaviour.
                if (
                    source.kind == "api_key"
                    and source.verification_pending is not None
                    and source.state.status == "standby"
                    and exc.detail != "modelHub.errors.authentication_failed"
                    and not (isinstance(exc.data, Mapping) and exc.data.get("upstream_status") is not None)
                ):
                    raise
                source.state = ModelHubSourceStateConfig(
                    status="error",
                    detail_key="models.source.error.unclassified",
                )
                await self._commit_synced(previous, config, fence_test=source.id)
                self._record_event(
                    agent="system",
                    kind="needs_action",
                    model_id=None,
                    reason="unclassified_error",
                    from_source=source.id,
                    from_label=source.display_name,
                    now=self.now(),
                )
                raise
            return {
                "source": self._source_payload(source),
                "removed_hops": removed_hops,
                "interrupted": would_interrupt,
            }

    async def _refresh_native_source(self, asked: ModelHubSourceConfig) -> None:
        """Add what a native Source's CLI lists to the Source and to that CLI's own menu.

        Nothing leaves: the list is what the CLI recommends, not all the account may run. The menu takes a name only
        here, with the answer in hand; a stored row is no evidence, since earlier releases dated their own guesses.
        The answer says nothing about the sign-in's health, so the Source's state stays.
        """

        discovered = await self._discover(asked)  # Starting a CLI takes seconds, so not under the lock.
        listed = [model.id for model in discovered]
        backend = cast(BackendName, _NATIVE_VENDOR_BACKENDS[asked.vendor])
        described = await asyncio.to_thread(
            self._models_dev_descriptions, listed, dict.fromkeys(listed, {asked.vendor}), fetch_catalog=False)
        withdrawn = await asyncio.to_thread(self._withdrawn_builtin_model_ids, backend)
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            source = self._source(config, asked.id)
            if source_identity(source) != source_identity(asked):
                raise ModelHubError("discovery_failed", status=502)  # Another sign-in's answer.
            overrides = self._merge_discovered_models(source, discovered)
            agent = config.agents[backend]
            known = withdrawn.union(
                agent.removed_model_ids, (row.id for row in agent.models), (row.id for row in source.models if row.retired))

            def derived(of: ModelHubConfig, model_id: str) -> ModelHubBackendModelConfig | None:
                candidate = self._provider_candidate(of, backend, model_id, described.get(model_id))
                return candidate[0] if candidate is not None else None

            changed = False
            for row in agent.models:
                # A row that still holds the efforts its Source gave it follows the Source; one a person set stays.
                if row.origin != "provider" or row.id not in listed:
                    continue
                before, after = derived(previous, row.id), derived(config, row.id)
                if before and after and row.reasoning_efforts == before.reasoning_efforts != after.reasoning_efforts:
                    row.reasoning_efforts, changed = after.reasoning_efforts, True
            for model_id in listed:
                if source.id in agent.sources.order and model_id not in known and (row := derived(config, model_id)):
                    agent.models.append(row)
                    changed = True
            await self._commit_synced(previous, config)
            self._record_reasoning_tier_overrides(source, overrides)
            if changed:
                await self._refresh_backend_catalog(backend)

    def _merge_discovered_models(
        self,
        source: ModelHubSourceConfig,
        discovered: list[DiscoveredModel],
    ) -> list[tuple[str, Literal["upstream", "catalog"]]]:
        """Admit newly listed models and refresh listed metadata; keep every row."""

        existing = list(source.models)
        manual = [model for model in existing if model.provenance == "manual"]
        overrides = self._apply_discovered_models(source, manual, discovered, allow_empty=True)
        listed = {model.id: model for model in source.models}
        merged = [listed.pop(model.id, model) for model in existing]
        # Existing rows keep their order, so an upstream that reorders its
        # listing changes nothing; new rows follow the active discovered slice.
        insert_at = max(
            (
                index + 1 for index, model in enumerate(existing)
                if model.provenance == "discovered" and not model.retired
            ),
            default=0,
        )
        source.models = [*merged[:insert_at], *listed.values(), *merged[insert_at:]]
        return overrides

    @staticmethod
    def _inventory_fingerprint(source: ModelHubSourceConfig) -> list[dict]:
        # When a model was last listed is not inventory.
        return [
            {key: value for key, value in model.to_payload().items() if key != "discovered_at"}
            for model in source.models
        ]

    @staticmethod
    def _eligible_for_agent(source: ModelHubSourceConfig, backend: str) -> bool:
        return source_eligible_for_backend(source, backend)

    @classmethod
    def _source_eligibility(cls, source: ModelHubSourceConfig, backend: str) -> dict:
        if cls._eligible_for_agent(source, backend):
            reason_key = None
        elif source.kind == "subscription":
            reason_key = "models.eligibility.subscription_wrong_client"
        else:
            reason_key = "models.eligibility.subscription_wrong_client"
        return {
            "source_id": source.id,
            "eligible": reason_key is None,
            "reason_key": reason_key,
        }

    @staticmethod
    def _invalid_source_order(
        *,
        rejected_keys: list[str] | None = None,
    ) -> ModelHubError:
        safe_rejected = []
        for key in rejected_keys or []:
            safe_rejected.append(
                key
                if (
                    0 < len(key) <= 64
                    and key.isascii()
                    and key[0].isalpha()
                    and all(character.isalnum() or character == "_" for character in key)
                    and not contains_credential_material(key)
                )
                else "[redacted]"
            )
        return ModelHubError(
            "invalid_source_order",
            data=(
                {"rejected_keys": safe_rejected}
                if safe_rejected
                else None
            ),
        )

    def _validate_agent_source_order(
        self,
        config: ModelHubConfig,
        backend: str,
        order: object,
    ) -> list[str]:
        if not isinstance(order, list):
            raise self._invalid_source_order()
        seen: set[str] = set()
        by_id = {source.id: source for source in config.sources}
        for source_id in order:
            if (
                not isinstance(source_id, str)
                or source_id in seen
                or source_id not in by_id
                or not self._eligible_for_agent(by_id[source_id], backend)
            ):
                raise self._invalid_source_order()
            seen.add(source_id)
        return list(order)

    async def set_agent_sources(self, backend: str, payload: object) -> dict:
        if backend not in MODEL_HUB_BACKENDS or not isinstance(payload, dict):
            raise self._invalid_source_order()
        allowed = {"order", "force", "would_remove_hops", "would_interrupt"}
        if "order" not in payload or set(payload) - allowed or (
            "force" in payload and not isinstance(payload["force"], bool)
        ):
            rejected = sorted(set(payload) - allowed)
            raise self._invalid_source_order(rejected_keys=rejected)

        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            agent = self._agent(config, backend)
            agent.sources.order = self._validate_agent_source_order(
                config,
                backend,
                payload.get("order"),
            )
            removed = self._removed_effective_hops(previous, config, backend=backend)
            unavailable = await self._read_unavailable_native_sources(previous, required=True)
            interrupted = self._introduced_interruptions(previous, config, unavailable)
            self._require_guard_plan(
                force=payload.get("force") is True,
                confirmed_remove_hops=payload.get("would_remove_hops"),
                confirmed_interruptions=payload.get("would_interrupt"),
                would_remove_hops=removed,
                would_interrupt=interrupted,
                error="source_in_route_chain" if removed else "source_last_supplier",
            )
            await self._commit_synced(previous, config)
            return self._agent_payload(config, agent, unavailable_source_ids=unavailable)

    def get_agent_sources(self, backend: str) -> dict:
        config = self.store.load()
        return self._agent_payload(
            config, self._agent(config, backend), live_recovery=self.recovery.annotations(config),
            fast_catalog=self._load_fast_mode_catalog(),
        )

    async def read_agent_sources(self, backend: str, *, for_picker: bool = True) -> dict:
        """``get_agent_sources`` for a caller on the controller loop, which owns the recovery state.

        Reading that state may wake its waiters, so it is read here; the config read and the payload are
        built off the loop.
        """
        config = await asyncio.to_thread(self.store.load)
        agent = self._agent(config, backend)
        live_recovery = self.recovery.annotations(config)
        # A cold engine can answer a turn after lazy start. Its picker snapshot
        # must not change the effort inherited by an already configured route.
        registered = await self.picker_registrations() if for_picker and agent.mode == "hub" else None
        unavailable = await self._read_unavailable_native_sources(config, backend) if agent.mode == "hub" else frozenset()
        return await asyncio.to_thread(
            lambda: self._agent_payload(
                config, agent, live_recovery=live_recovery, fast_catalog=self._load_fast_mode_catalog(),
                registered=registered, unavailable_source_ids=unavailable,
            )
        )

    async def set_agent_chain(self, backend: str, model_id: object, payload: object) -> dict:
        if (
            backend not in MODEL_HUB_BACKENDS
            or not isinstance(model_id, str)
            or normalized_model_id(model_id) != model_id
            or not isinstance(payload, dict)
            or set(payload)
            - {"hops", "cache_ttl", "force", "would_remove_hops", "would_interrupt"}
            or "hops" not in payload
            or ("force" in payload and not isinstance(payload["force"], bool))
        ):
            raise ModelHubError("mapping_target_unavailable", status=409)
        try:
            route = ModelHubRouteConfig.from_payload({
                "hops": payload["hops"],
                "cache_ttl": payload.get("cache_ttl"),
            })
            if any(normalized_model_id(hop["model_id"]) != hop["model_id"] for hop in payload["hops"]):
                raise ValueError("noncanonical model")
        except (TypeError, ValueError) as error:
            if payload.get("cache_ttl") is not None:
                raise ModelHubError(
                    "cache_ttl_unsupported",
                    status=422,
                    data={"reason": str(error)},
                ) from None
            raise ModelHubError("mapping_target_unavailable", status=409) from None
        return await self._write_agent_chain(backend, model_id, route, payload)

    def _validate_route_override(
        self,
        config: ModelHubConfig,
        backend: str,
        model_id: object,
        route: ModelHubRouteConfig | None,
    ) -> ModelHubAgentSupplyConfig:
        agent = self._agent(config, backend)
        if agent.mode == "direct":
            raise self._direct_mode_error()
        if not isinstance(model_id, str) or normalized_model_id(model_id) != model_id or (
            model_id not in self._agent_menu_model_ids(agent)
        ):
            raise ModelHubError("mapping_target_unavailable", status=409)
        if route is not None:
            try:
                validate_cache_ttl_override(config, cast(BackendName, backend), route)
            except ValueError as error:
                raise ModelHubError(
                    "cache_ttl_unsupported",
                    status=422,
                    data={"reason": str(error)},
                ) from None
        by_id = {source.id: source for source in config.sources}
        old_pairs = {
            (hop.source_id, hop.model_id)
            for hop in agent.routes.get(model_id, ModelHubRouteConfig()).hops
        }
        for hop in route.hops if route is not None else ():
            source = by_id.get(hop.source_id)
            if source is None or not self._eligible_for_agent(source, backend):
                raise ModelHubError("mapping_target_unavailable", status=409)
            # Existing exact targets keep their load-time identity; only a new
            # source/target identity is subject to new-ID admission.
            persisted_target = (hop.source_id, hop.model_id) in old_pairs or any(
                model.id == hop.model_id for model in source.models
            )
            if not persisted_target and canonical_model_id(hop.model_id) != hop.model_id:
                raise ModelHubError("mapping_target_unavailable", status=409)
            if hop.model_id in relay_families(source, backend):
                continue
            if source_supports_passthrough(source):
                valid = not source_model_retired(source, hop.model_id)
            else:
                valid = (hop.source_id, hop.model_id) in old_pairs or any(
                    model.id == hop.model_id and not model.retired for model in source.models
                )
            if not valid:
                raise ModelHubError("mapping_target_unavailable", status=409)
        if route is not None and route.hops and (prior := agent.routes.get(model_id)) is not None:
            route.set_aside_hops = prior.set_aside_hops
        return agent

    def preview_agent_chain(self, backend: str, model_id: object, payload: object) -> dict:
        return self._agent_chain(self._preview_config(backend, model_id, payload), backend, model_id)

    def _preview_config(self, backend: str, model_id: object, payload: object) -> ModelHubConfig:
        if not isinstance(payload, dict) or set(payload) != {"manual_override"}:
            raise ModelHubError("mapping_target_unavailable", status=409)
        raw = payload["manual_override"]
        try:
            route = ModelHubRouteConfig.from_payload(raw) if raw is not None else None
            if raw is not None and any(normalized_model_id(hop["model_id"]) != hop["model_id"] for hop in raw["hops"]):
                raise ValueError("noncanonical model")
        except (TypeError, ValueError) as error:
            if isinstance(raw, dict) and raw.get("cache_ttl") is not None:
                raise ModelHubError(
                    "cache_ttl_unsupported",
                    status=422,
                    data={"reason": str(error)},
                ) from None
            raise ModelHubError("mapping_target_unavailable", status=409) from None
        config = self._clone_config(self.store.load())
        agent = self._validate_route_override(config, backend, model_id, route)
        route = normalized_model_hub_override(route)
        if route is None:
            agent.routes.pop(model_id, None)
        else:
            agent.routes[model_id] = route
        return config

    async def delete_agent_chain(self, backend: str, model_id: object, payload: object = None) -> dict:
        if payload is None:
            payload = {}
        if not isinstance(payload, dict) or set(payload) - {"force", "would_remove_hops", "would_interrupt"} or (
            "force" in payload and not isinstance(payload["force"], bool)
        ):
            raise ModelHubError("mapping_target_unavailable", status=409)
        return await self._write_agent_chain(backend, model_id, None, payload)

    async def _write_agent_chain(
        self,
        backend: str,
        model_id: object,
        route: ModelHubRouteConfig | None,
        payload: dict,
    ) -> dict:

        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            agent = self._validate_route_override(config, backend, model_id, route)
            route = normalized_model_hub_override(route)
            if route is None:
                agent.routes.pop(model_id, None)
            else:
                agent.routes[model_id] = route
            removed_hops = self._removed_effective_hops(previous, config, backend=backend, model_id=model_id)
            unavailable = await self._read_unavailable_native_sources(previous, required=True)
            interrupted = self._introduced_interruptions(previous, config, unavailable)
            if interrupted or (route is None and removed_hops):
                self._require_guard_plan(
                    force=payload.get("force") is True,
                    confirmed_remove_hops=payload.get("would_remove_hops"),
                    confirmed_interruptions=payload.get("would_interrupt"),
                    would_remove_hops=removed_hops,
                    would_interrupt=interrupted,
                    error="source_last_supplier" if interrupted else "source_in_route_chain",
                )
            await self._commit_synced(previous, config)
            return {
                "chain": self._agent_chain(config, backend, model_id, unavailable_source_ids=unavailable),
                "removed_hops": removed_hops,
                "interrupted": interrupted,
            }

    @staticmethod
    def _catalog_model_payload(model: ModelHubBackendModelConfig) -> dict:
        row = model.to_payload()
        if model.origin == "provider":
            row["reasoning_efforts"] = ordered_efforts(model.reasoning_efforts)
        return {**row, "locked": False, "routeable": True}

    def _catalog_models_payload(
        self,
        agent: ModelHubAgentSupplyConfig,
    ) -> list[dict]:
        hidden = self._hidden_retired_model_ids(agent)
        return [self._catalog_model_payload(model) for model in agent.models if model.id not in hidden]

    def _withdrawn_builtin_model_ids(self, backend: BackendName) -> set[str]:
        # Either catalog may withdraw a model; the remote one does so without a
        # release. A stale remote cache schedules the controller-owned refresh,
        # whose completion reconciles the snapshot, so a new tombstone reaches
        # the picker without waiting for a restart. A retired id the current
        # snapshot revives is not withdrawn.
        from vibe.backend_model_catalog import (
            load_bundled_catalog,
            load_cached_remote_catalog,
            retired_backend_model_ids,
            unlisted_retired_backend_model_ids,
        )

        retired = (
            retired_backend_model_ids(backend, load_bundled_catalog())
            | retired_backend_model_ids(backend, load_cached_remote_catalog())
            | unlisted_retired_backend_model_ids(backend)
        )
        if not retired:
            return set()
        return retired - {item["id"] for item in self._current_builtin_models(backend)}

    def _hidden_retired_model_ids(self, agent: ModelHubAgentSupplyConfig) -> set[str]:
        # A retired built-in stays persisted and routeable, so any session,
        # channel, or Agent pin keeps working; it only leaves picker
        # projections. A row a manual route pins or the backend currently
        # requests stays visible.
        withdrawn = self._withdrawn_builtin_model_ids(cast(BackendName, agent.backend))
        if not withdrawn:
            return set()
        requested = self._requested_model(agent)
        return {
            model.id
            for model in agent.models
            if model.origin == "builtin"
            and model.id in withdrawn
            and model.id != requested
            and normalized_model_hub_override(agent.routes.get(model.id)) is None
        }

    @staticmethod
    def _picker_row_offered(row: dict, route: ModelHubTurnResolution) -> bool:
        # Typed and models.dev choices are explicit catalog entries, not discovery
        # claims. A provider or built-in origin alone does not identify its writer.
        return row["origin"] in {"manual", "models_dev"} or any(hop.supply_eligible for hop in route.inspected_hops)

    def backend_catalog_models(self, backend: str, *, registered: RegisteredModels | None = None) -> list[dict]:
        if backend not in MODEL_HUB_BACKENDS:
            raise ModelHubError("mapping_target_unavailable", status=404)
        config = self.store.load()
        agent = config.agents[backend]
        rows = self._catalog_models_payload(agent)
        if agent.mode == "hub":
            config = registered_picker_config(config, registered)
            declarations = {s.id: member_metadata(s) for s in config.sources}
            if registered is not None or any(declarations.values()) or any(
                relay_families(source, backend) for source in config.sources
            ):
                for row in rows:
                    route = resolve_model_hub_turn(config, cast(BackendName, backend), row["id"])
                    if registered is not None:
                        row["routeable"] = self._picker_row_offered(row, route)
                    row.update(route_metadata(route, declarations))
        return rows

    def _agent_payload(
        self, config: ModelHubConfig, agent: ModelHubAgentSupplyConfig,
        *, live_recovery: Mapping[tuple[str, str], SourceRecoveryAnnotation] | None = None,
        fast_catalog: FastModeCatalog | None = None, registered: RegisteredModels | None = None,
        unavailable_source_ids: frozenset[str] | None = None,
    ) -> dict:
        """``fast_catalog`` is a freshly read fast-tier index, from a caller off the loop.

        Without one, the payload uses the index last read, which takes no I/O:
        mutation responses are built on the controller loop.
        """
        backend = cast(BackendName, agent.backend)
        if agent.mode == "hub":
            config = registered_picker_config(config, registered)
        hidden = self._hidden_retired_model_ids(agent)
        builtin_models = (
            [model.id for model in agent.models if model.id not in hidden]
            if agent.menu_kind == "fixed"
            else None
        )
        requested_model = self._requested_model(agent)
        if unavailable_source_ids is None:
            unavailable_source_ids = self._unavailable_native_sources(config, backend)
        now = self.now()
        if live_recovery is None:
            live_recovery = self.recovery_annotations(config)
        resolution = resolve_model_hub_turn(
            config,
            backend,
            requested_model,
            now=now,
            unavailable_source_ids=unavailable_source_ids,
            live_recovery=live_recovery,
        )
        menu_models = [model for model in agent.models if model.id not in hidden]
        model_resolutions = {
            model.id: resolve_model_hub_turn(
                config, backend, model.id, now=now, unavailable_source_ids=unavailable_source_ids,
                live_recovery=live_recovery,
            )
            for model in menu_models
        }
        model_supply = [
            {
                "model_id": model_id,
                **({"route_reason": "set_aside"} if model_resolution.route_reason == "set_aside" else {}),
                "chain_length": len(model_resolution.inspected_hops),
                "route_origin": model_resolution.route_origin,
                "has_runnable_hop": bool(model_resolution.candidate_hops),
            }
            for model_id, model_resolution in model_resolutions.items()
        ]
        # A Direct Agent's turns never reach the gateway that applies the fast tier.
        if agent.mode != "hub":
            fast_catalog = None
        elif fast_catalog is None:
            fast_catalog = self._fast_mode_catalog
        # Each menu model's fast-tier hop, and what that hop's last fast response said.
        fast_hops = {
            model.id: self._fast_mode_hop(backend, model_resolutions[model.id], fast_catalog)
            for model in menu_models
            if fast_catalog is not None
        }
        # Only Hub turns reach the evidence; a Direct Agent's menu is the backend's own.
        declarations = {s.id: member_metadata(s) for s in config.sources if agent.mode == 'hub'}
        row_facts = {mid: route_metadata(res, declarations) for mid, res in model_resolutions.items()}
        effort_menus = {
            model.id: (
                self._effort_menu(backend, replace(model, reasoning_efforts=row_facts[model.id]['family_efforts'])
                                  if 'family_efforts' in row_facts[model.id] else model, model_resolutions[model.id], now)
                if agent.mode == "hub"
                else {"omitted": [], "not_on": {}}
            )
            for model in menu_models
        }
        selected_model_id = (
            (resolution.requested_model or None)
            if agent.mode == "hub"
            else None
        )
        selected_model_explicit = agent.mode == "hub" and bool(requested_model)
        current_chain_source_ids = {
            source.id
            for source in resolution.matching_sources
        }
        sources = (
            {
                "order": config.effective_source_order(agent.backend),
                **({
                    "set_aside_sources": [source.to_payload() for source in config.set_aside_sources],
                    "set_aside_order": list(config.set_aside_orders.get(backend, ())),
                } if config.set_aside_sources else {}),
                "eligibility": [
                    {
                        **self._source_eligibility(
                            source,
                            agent.backend,
                        ),
                        "in_current_model_chain": (
                            source.id in current_chain_source_ids
                            if selected_model_id is not None
                            else None
                        ),
                        "process_availability_reason": (
                            "native_cli_unavailable"
                            if source.id in unavailable_source_ids
                            else None
                        ),
                    }
                    for source in sorted(config.sources, key=lambda item: item.id)
                ],
            }
            if agent.mode == "hub"
            else None
        )
        selected_by_agent = (
            self.selected_agent_override(backend)
            if agent.mode == "hub" and self.selected_agent_override is not None
            else None
        )
        named_agents = []
        if self.named_agents_override is not None:
            for name, pinned_model in self.named_agents_override(backend):
                requested = self._menu_model_for_selection(
                    agent, str(pinned_model or "").strip()
                )
                named_resolution = resolve_model_hub_turn(
                    config,
                    backend,
                    requested,
                    now=now,
                    unavailable_source_ids=unavailable_source_ids,
                    live_recovery=live_recovery,
                )
                named_agents.append(
                    {
                        "name": name,
                        "effective_model_id": named_resolution.requested_model or None,
                        "supply_status": (
                            named_resolution.supply_status
                            if agent.mode == "hub" and named_resolution.requested_model
                            else None
                        ),
                        "route_reason": (
                            named_resolution.route_reason
                            if agent.mode == "hub" and named_resolution.requested_model
                            else None
                        ),
                    }
                )
        agent_payload = agent.to_agent_supply_payload()
        agent_payload["routes"] = (
            agent_payload["routes"] if agent.mode == "hub" else None
        )
        return {
            **agent_payload,
            "selected_by_agent": selected_by_agent,
            "selected_model_id": selected_model_id,
            "selected_model_explicit": selected_model_explicit,
            # The UI must distinguish an installed backend CLI from a configured
            # Model Hub route. Keep this host fact at the controller boundary.
            "cli_present": self._cli_present(backend),
            # Switched on in Settings · Backends. Orthogonal to cli_present: an
            # installed CLI can be off, and the Models page draws an off backend
            # as off rather than as a live route.
            "backend_enabled": self._backend_enabled(backend),
            "sources": sources,
            "supply_status": (
                resolution.supply_status
                if agent.mode == "hub" and resolution.requested_model
                else None
            ),
            "model_supply": model_supply if agent.mode == "hub" else None,
            "named_agents": named_agents,
            "catalog_models": [
                {
                    **model,
                    **row_facts[model['id']],
                    "routeable": (
                        self._picker_row_offered(model, model_resolutions[model["id"]])
                        if registered is not None and agent.mode == "hub" else model["routeable"]
                    ),
                    "effort_menu": effort_menus[model["id"]],
                    "fast_mode": fast_hops.get(model["id"]) is not None,
                    "fast_mode_confirmed": (
                        self.fast_tier_observations.confirmed(*hop)
                        if (hop := fast_hops.get(model["id"])) is not None
                        else None
                    ),
                }
                for model in self._catalog_models_payload(agent)
            ],
            "builtin_models": builtin_models,
        }

    def _candidate_suppliers(
        self,
        config: ModelHubConfig,
        backend: BackendName,
        candidate_id: str,
    ) -> tuple[list[dict], Optional[str], list[str]]:
        source_by_id = {source.id: source for source in config.sources}
        suppliers: list[dict] = []
        display_name: Optional[str] = None
        reasoning_efforts: list[str] = []
        for hop in self._matching_menu_model_hops(config, backend, candidate_id):
            source = source_by_id[hop.source_id]
            model = next(
                (
                    item
                    for item in source.models
                    if item.id == hop.model_id and not item.retired
                ),
                None,
            )
            if model is None:
                continue
            suppliers.append(
                {
                    "source_id": source.id,
                    "source_name": source.display_name,
                    "model_id": hop.model_id,
                }
            )
            proposed_name, proposed_efforts = _storable_backend_model_metadata(
                model.display_name,
                (
                    catalog_wire_efforts(model.id, model.reasoning_efforts)
                    if model.reasoning_efforts_source == "catalog"
                    else model.reasoning_efforts
                ),
            )
            if display_name is None and proposed_name is not None:
                display_name = proposed_name
            for effort in proposed_efforts:
                if effort not in reasoning_efforts:
                    reasoning_efforts.append(effort)
        # The primary relay's choices seed a new catalog row as well as its
        # live display. Do not union different Sources' fixed tiers.
        if suppliers and config.agents[backend].mode == "hub":
            primary = source_by_id[suppliers[0]["source_id"]]
            family = relay_families(primary, backend).get(candidate_id)
            if family:
                reasoning_efforts = list(family.members)
        return suppliers, display_name, reasoning_efforts

    def _models_dev_descriptions(
        self, model_ids: list[str], listed_by: Mapping[str, Collection[str]], *, fetch_catalog: bool = True,
    ) -> dict[str, dict]:
        """Conservative models.dev descriptions for provider candidates; empty when unknown.

        The description is optional: an unreadable catalog leaves every
        candidate as its suppliers describe it rather than failing the picker.
        """

        if not model_ids:
            return {}
        from vibe.models_dev_catalog import cached_models_dev_catalog, models_dev_metadata_matches

        try:
            catalog = self.models_dev_catalog() if fetch_catalog else cached_models_dev_catalog(projected=True)
            return models_dev_metadata_matches(model_ids, catalog, listed_by=listed_by)
        except Exception as exc:  # noqa: BLE001 - optional metadata never fails a read
            logger.info("Model Hub candidates have no models.dev metadata: %s", type(exc).__name__)
            return {}

    def _has_models_dev_copy(self, fetch_catalog: bool) -> bool:
        from vibe.models_dev_catalog import cached_models_dev_catalog

        try:
            return bool(self.models_dev_catalog() if fetch_catalog else cached_models_dev_catalog(projected=True))
        except Exception:  # noqa: BLE001 - unreadable is as good as none
            return False

    def _provider_candidate(
        self,
        config: ModelHubConfig,
        backend: BackendName,
        model_id: str,
        match: Mapping[str, Any] | None,
    ) -> tuple[ModelHubBackendModelConfig, list[dict], tuple[str, ...]] | None:
        """Build the catalog row a provider-supplied model is added as.

        Returns the admitted row, its suppliers in Source order, and the
        models.dev fields that filled it, or None when the id is not admissible.
        """

        from vibe.models_dev_catalog import native_protocol_for_model_id

        suppliers, display_name, reasoning_efforts = self._candidate_suppliers(
            config,
            backend,
            model_id,
        )
        # Suppliers speak first, models.dev fills what they left unsaid, and
        # an unstated ladder falls back to the tiers the backend's request
        # protocol accepts, unless models.dev says the model cannot reason.
        # Vibey has no native protocol pin and must not receive guessed tiers.
        enrichment = (
            {field: match[field] for field in _MODELS_DEV_CANDIDATE_FIELDS}
            if match is not None
            else {}
        )
        if reasoning_efforts and enrichment.get("supports_reasoning") is False:
            # A supplier's ladder outranks the catalog's flag, and a false
            # flag would suppress that ladder at launch.
            enrichment["supports_reasoning"] = None
        display_name = display_name or (match or {}).get("display_name")
        if not reasoning_efforts and match is not None:
            reasoning_efforts = list(match["reasoning_efforts"])
        if backend != "vibey" and not reasoning_efforts and enrichment.get("supports_reasoning") is not False:
            request_protocol = _FIXED_BACKEND_PROTOCOLS.get(
                backend
            ) or native_protocol_for_model_id(model_id)
            reasoning_efforts = list(PROTOCOL_REASONING_EFFORT_DEFAULTS[request_protocol])
        admitted = admissible_backend_model(
            backend,
            model_id,
            {
                "origin": "provider",
                "display_name": display_name,
                "reasoning_efforts": reasoning_efforts,
                **enrichment,
                **(
                    {"native_protocol": native_protocol_for_model_id(model_id)}
                    if backend == "opencode"
                    else {}
                ),
            },
        )
        if admitted is None:
            return None
        return admitted, suppliers, tuple(enrichment)

    def agent_model_candidates(self, backend: str, *, registered: RegisteredModels | None = None) -> dict:
        agent_backend = cast(BackendName, backend)
        config = self.store.load()
        agent = self._agent(config, backend)
        if agent.mode == "hub":
            config = registered_picker_config(config, registered)
        from vibe.models_dev_catalog import native_protocol_for_model_id

        def protocol_payload(model_id: str) -> dict[str, str]:
            if backend != "opencode":
                return {}
            return {"native_protocol": native_protocol_for_model_id(model_id)}

        menu_models = self._catalog_models_payload(agent)
        menu_ids = {model["id"] for model in menu_models}
        snapshot = self._current_builtin_models(agent_backend)
        builtin_ids: set[str] = set()
        builtin = []
        for item in snapshot:
            model_id = item["id"]
            display_name, reasoning_efforts = _storable_backend_model_metadata(
                item.get("display_name"),
                item.get("reasoning_efforts"),
            )
            admitted = admissible_backend_model(
                agent_backend,
                model_id,
                {
                    "origin": "builtin",
                    "display_name": display_name,
                    "reasoning_efforts": reasoning_efforts,
                    **protocol_payload(model_id),
                },
            )
            if admitted is None:
                continue
            builtin_ids.add(admitted.id)
            if admitted.id in menu_ids:
                continue
            suppliers, _source_label, _source_efforts = self._candidate_suppliers(
                config,
                agent_backend,
                admitted.id,
            )
            builtin.append(
                {
                    "id": admitted.id,
                    "display_name": admitted.display_name,
                    "reasoning_efforts": admitted.reasoning_efforts,
                    "suppliers": suppliers,
                    "origin": "builtin",
                    **protocol_payload(admitted.id),
                }
            )

        provider_ids: list[str] = []
        hint_listings: dict[str, set[str]] = {}
        # A source inventory (a native subscription lists the full fixed menu)
        # never re-offers a withdrawn built-in, whether or not a row persists;
        # a still-visible pinned row is already in the menu.
        withdrawn = self._withdrawn_builtin_model_ids(agent_backend)
        source_by_id = {source.id: source for source in config.sources}
        for source_id in agent.sources.order:
            source = source_by_id.get(source_id)
            if source is None or not self._eligible_for_agent(source, backend):
                continue
            for model, candidate_id in offered_models(source, backend, fold=agent.mode == "hub"):
                if backend == "vibey" and model.provenance == "discovered":
                    hint_listings.setdefault(source_id, set()).add(candidate_id)
                if (
                    candidate_id in withdrawn
                    or candidate_id in menu_ids
                    or candidate_id in builtin_ids
                    or candidate_id in provider_ids
                ):
                    continue
                provider_ids.append(candidate_id)

        providers = []
        # Current flagships first, as the built-in menus list them, rather than in
        # whatever order a provider's listing happens to use (often alphabetical,
        # which puts the oldest models on top).
        provider_ids = self._flagship_first(provider_ids)
        described = self._models_dev_descriptions(provider_ids, listed_by_subscriptions(config.sources))
        for model_id in provider_ids:
            candidate = self._provider_candidate(
                config,
                agent_backend,
                model_id,
                described.get(model_id),
            )
            if candidate is None:
                continue
            admitted, suppliers, enriched_fields = candidate
            providers.append(
                {
                    "id": admitted.id,
                    "display_name": admitted.display_name,
                    "reasoning_efforts": ordered_efforts(admitted.reasoning_efforts),
                    "suppliers": suppliers,
                    "origin": "provider",
                    **{
                        field: getattr(admitted, field)
                        for field in enriched_fields
                    },
                    **({"match_kind": described[model_id]["match_kind"]} if enriched_fields else {}),
                    **protocol_payload(admitted.id),
                }
            )
        in_list = []
        for model in menu_models:
            suppliers, source_label, source_efforts = self._candidate_suppliers(
                config,
                agent_backend,
                model["id"],
            )
            provider_candidate = admissible_backend_model(
                agent_backend,
                model["id"],
                {
                    "origin": "provider",
                    "display_name": source_label,
                    "reasoning_efforts": source_efforts,
                },
            )
            in_list.append(
                {
                    "id": model["id"],
                    "display_name": model["display_name"],
                    "reasoning_efforts": model["reasoning_efforts"],
                    "suppliers": suppliers,
                    "origin": model["origin"],
                    "group_if_removed": (
                        "builtin"
                        if model["id"] in builtin_ids
                        else "providers"
                        if suppliers and provider_candidate is not None
                        else None
                    ),
                    **protocol_payload(model["id"]),
                }
            )
        result = {"builtin": builtin, "providers": providers, "in_list": in_list}
        if agent.mode == 'hub':
            display_candidates(result, config, backend)
            providers = result['providers']
        if backend == "vibey":
            from .new_model_hint import since_first_listing

            new_ids = since_first_listing(hint_listings).difference(agent.removed_model_ids)
            result["new_model_ids"] = [
                row["id"] for row in providers
                if row["id"] in new_ids and row["suppliers"] and _first_party_agent_model(described.get(row["id"], {}))
            ]
        return result

    async def read_agents(self, *, registered: RegisteredModels | None = None) -> list[dict]:
        config = await asyncio.to_thread(self.store.load)
        unavailable = await self._read_unavailable_native_sources(config)
        return await asyncio.to_thread(self._list_agents, config, self.recovery.annotations(config), registered, unavailable)

    def list_agents(self, *, registered: RegisteredModels | None = None) -> list[dict]:
        config = self.store.load()
        return self._list_agents(config, self.recovery.annotations(config), registered, None)

    def _list_agents(
        self, config: ModelHubConfig, live_recovery: Mapping[tuple[str, str | None], SourceRecoveryAnnotation],
        registered: RegisteredModels | None, unavailable: frozenset[str] | None,
    ) -> list[dict]:
        fast_catalog = self._load_fast_mode_catalog()
        return [
            self._agent_payload(config, config.agents[backend], live_recovery=live_recovery,
                                fast_catalog=fast_catalog, registered=registered, unavailable_source_ids=unavailable)
            for backend in MODEL_HUB_BACKENDS
        ]

    def refresh_cli_presence(
        self,
        *,
        include_npm_global: bool = False,
        backends: tuple[BackendName, ...] | None = None,
    ) -> None:
        if self.cli_presence_refresh is None:
            return
        try:
            self.cli_presence_refresh(include_npm_global, backends)
        except Exception:
            logger.warning("Model Hub CLI presence refresh failed", exc_info=True)

    def _backend_enabled(self, backend: BackendName) -> bool:
        # Vibey is built in and cannot be switched off. An unknown answer reads
        # as on, so a failed probe never hides a backend that may be running.
        if backend == "vibey" or self.backend_enabled_override is None:
            return True
        try:
            return bool(self.backend_enabled_override(backend))
        except Exception:
            logger.warning("Model Hub backend enablement probe failed for %s", backend, exc_info=True)
            return True

    def _cli_present(self, backend: BackendName) -> bool:
        if backend == "vibey":
            return False
        if self.cli_present_override is None:
            return False
        try:
            return bool(self.cli_present_override(backend))
        except Exception:
            logger.warning("Model Hub CLI presence probe failed for %s", backend, exc_info=True)
            return False

    async def _native_config_blocks_launch(self, config: ModelHubConfig, backend: str) -> bool:
        # Native auth stays beside the Hub, but a config the CLI cannot parse
        # fails every launch.
        completed = self.migration_journal.completed() or {}
        available = await asyncio.to_thread(
            scan_native_configs, config,
            mask_credential=_mask_credential,
            home=self.migration_home,
            validate_base_url=_validated_base_url,
            legacy_auth=(
                self.store.native_auth_snapshot((backend,))
                if isinstance(self.store, V2ModelHubConfigStore) else None
            ),
            project_roots=await asyncio.to_thread(self.migration_project_roots),
            clean_native_stores=completed.get("clean_native_stores"),
            retained_native_ids=completed.get("retained_native_ids"),
        )
        return any(item.backend == backend and item.config_blocker for item in available)

    def _carry_agent_selections(
        self,
        config: ModelHubConfig,
        backend: BackendName,
        *,
        native_sources: Collection[tuple[str, str]] = (),
        fetch_catalog: bool = True,
    ) -> None:
        """Give each Agent's model a Gateway menu row when a Source serves it.

        Called after confirmed migration or as a backend enters Gateway mode.
        Direct mode never reads the Gateway menu, so an Agent there keeps a
        model its CLI offered, and an
        OpenCode one spells it with its own provider (``openai/gpt-5.6-sol``).
        The row added is the one the picker adds for a provider model, only
        when a Source in this backend's default routing lists it. The Agent's
        selection itself is untouched, so switching back to Direct still runs
        it. A row the user removed stays removed, and a selection nothing
        serves stays visible as an Agent that needs attention. During migration,
        a static Source carried from that selection's native provider can retain
        the menu identity without claiming inventory or automatic supply. The
        selection remains unsupplied until discovery or an explicit manual hop.
        """

        if self.named_agents_override is None:
            return
        agent = config.agents[backend]
        source_by_id = {source.id: source for source in config.sources}
        carried: list[str] = []
        for _name, selected in self.named_agents_override(backend):
            selected = str(selected or "").strip()
            menu_ids = {model.id for model in agent.models}
            if not selected or self._menu_model_for_selection(agent, selected) in menu_ids:
                continue
            if backend == "opencode" and native_sources:
                provider, separator, model = selected.partition("/")
                if not separator or not model or not any(
                    native_provider == provider for native_provider, _ in native_sources
                ):
                    # A same-named inventory entry from a different provider
                    # does not consent to migrating this Direct selection.
                    continue
            candidates = (
                opencode_menu_model_candidates(selected)
                if backend == "opencode"
                else (selected,)
            )
            served = next(
                (
                    candidate
                    for candidate in candidates
                    if candidate not in agent.removed_model_ids
                    and candidate not in carried
                    and self._matching_menu_model_hops(config, backend, candidate)
                ),
                None,
            )
            if served is None and native_sources:
                provider, separator, model = selected.partition("/")
                native_model = model if backend == "opencode" and separator else selected
                if (
                    (backend != "opencode" or (provider and separator and model))
                    and native_model not in agent.removed_model_ids
                    and native_model not in carried
                    and any(
                        (backend != "opencode" or native_provider == provider)
                        and source_id in agent.sources.order
                        and (source := source_by_id.get(source_id)) is not None
                        and self._eligible_for_agent(source, backend)
                        and source_supports_passthrough(source)
                        and not source_model_retired(source, native_model)
                        for native_provider, source_id in native_sources
                    )
                ):
                    served = native_model
            if served is not None:
                carried.append(served)
        if not carried:
            return
        described = self._models_dev_descriptions(
            carried, listed_by_subscriptions(config.sources), fetch_catalog=fetch_catalog)
        for model_id in carried:
            candidate = self._provider_candidate(
                config,
                backend,
                model_id,
                described.get(model_id),
            )
            if candidate is not None:
                agent.models.append(candidate[0])
        if backend == "opencode":
            agent.menu = ModelHubMenuConfig(
                view=agent.menu.view if agent.menu else "featured",
                checked=[model.id for model in agent.models],
            )

    def _seed_vibey(self, config: ModelHubConfig, *, fetch_catalog: bool = True) -> bool:
        """Give a pending Vibey entry its starting supply, in place; whether it took.

        Its Sources are every existing one this backend may use, placed as a
        newly created Source would be. Its models are the built-in Agents'
        selections, in order, that one of those Sources lists, each added as the
        picker adds a provider model. With none qualifying, Vibey starts on one
        model the Sources list (``_vibey_starting_model``), so a new install's
        default Agent can run once setup places a Source; a model nothing can
        describe leaves the list empty. The seed counts only once it has placed a
        Source: until then the entry stays pending, so the first Source the user
        adds still brings every Source and the starting models with it. Each
        mutation that adds Sources seeds after its Sources are final, so one
        that adds several seeds from all of them.
        """

        agent = config.agents["vibey"]
        if agent.models or agent.removed_model_ids:
            # The user has already configured (or intentionally emptied) Vibey's
            # catalog: never overwrite their choice on a later discovery.
            config.vibey_supply_pending = False
            return False
        placeable = [
            source
            for source in config.sources
            if self._eligible_for_agent(source, "vibey")
            and (source.kind != "subscription" or self._subscription_serves_backend(agent, source, "vibey"))
        ]
        if not placeable:
            return False
        # A starting model is one a placed Source's own inventory lists; a
        # route, passthrough included, is no evidence. If eligible Source(s)
        # exist (for example an API key saved while offline) without any
        # discovered models yet, keep `vibey_supply_pending` set so the first
        # discovery that returns models seeds Vibey once.
        listed = {
            model.id
            for source in placeable
            for model in source.models
            if not model.retired
        }
        if not listed:
            return False
        # Startup prefetches outside the mutation lock. A seed that still has
        # no copy uses the existing catalog backfill when one arrives.
        config.vibey_supply_pending = False
        for source in config.sources:
            self._apply_source_placement(config, source, ("vibey",))
        selections = self.builtin_agent_models_override() if self.builtin_agent_models_override else ()
        model_ids: list[str] = []
        for backend, selected in selections:
            served = next(
                (
                    candidate
                    for candidate in (
                        opencode_menu_model_candidates(selected)
                        if backend == "opencode"
                        else (selected,)
                    )
                    if candidate in listed
                ),
                None,
            )
            if served is not None and served not in model_ids:
                model_ids.append(served)
        described = self._models_dev_descriptions(
            model_ids, listed_by_subscriptions(config.sources), fetch_catalog=fetch_catalog)
        rows = []
        for model_id in model_ids:
            match = described.get(model_id)
            # A selection is a person's choice for a native Agent: only a description
            # that rules out an Agent's turn keeps it from starting Vibey.
            if match is not None and _described_as_unfit_for_agent_turns(match):
                continue
            candidate = self._provider_candidate(config, "vibey", model_id, match)
            if candidate is not None:
                rows.append(candidate[0])
        if not rows:
            starting = self._vibey_starting_model(config, fetch_catalog=fetch_catalog)
            rows = [starting] if starting is not None else []
        agent.models = rows
        return True

    def _vibey_starting_model(
        self, config: ModelHubConfig, *, fetch_catalog: bool = True,
    ) -> ModelHubBackendModelConfig | None:
        """The one model a seed with no qualifying selection starts Vibey on, or ``None``.

        The first model, in Vibey's Source order and then each Source's own
        inventory order, that models.dev describes (by the exact match the
        picker's candidates use) as taking tool calls and producing text: the
        least an Agent's turn needs. A model models.dev does not know is never
        guessed at, so an inventory it cannot describe starts Vibey with none.
        Where there is no models.dev copy at all, as behind a network that lets only
        the provider through, a model of the built-in menus runs an Agent's turn too;
        ``backfill_models_dev_limits`` completes its row when a copy arrives.
        """

        source_by_id = {source.id: source for source in config.sources}
        listed = list(
            dict.fromkeys(
                candidate_id
                for source_id in config.agents["vibey"].sources.order
                if (source := source_by_id.get(source_id)) is not None
                for _, candidate_id in offered_models(source, "vibey")
            )
        )
        # The flagship among them when the built-in menus know one, so a new install
        # starts on what the wizard recommends rather than on a listing's first row.
        listed = self._flagship_first(listed)
        described = self._models_dev_descriptions(
            listed, listed_by_subscriptions(config.sources), fetch_catalog=fetch_catalog)
        known = None if described or self._has_models_dev_copy(fetch_catalog) else self._builtin_rank()
        for model_id in listed:
            match = described.get(model_id)
            if known(model_id) is None if known else match is None or not _described_as_fit_for_agent_turns(match):
                continue
            candidate = self._provider_candidate(config, "vibey", model_id, match)
            if candidate is not None:
                return candidate[0]
        return None

    async def _announce_vibey_seed(self) -> None:
        """Announce a committed seed as the Vibey catalog change it is.

        Like every catalog mutation it ends in ``_refresh_backend_catalog``,
        whose owner reconciles the built-in Vibey Agent's model. The seed is already
        committed, so a failed announcement is logged; the next start reconciles.
        """

        try:
            await self._refresh_backend_catalog("vibey")
        except Exception:  # noqa: BLE001 - the committed supply stands
            logger.warning("Model Hub: Vibey's seeded catalog was not announced", exc_info=True)

    async def seed_vibey_supply(self) -> list[str]:
        """Seed a pending Vibey entry from the Sources that existed at startup.

        Source creation seeds a pending entry in its own mutation; this covers
        Sources that predate Vibey. Returns the seeded model ids.
        """

        if not self.store.load().vibey_supply_pending:
            return []
        # Seeded rows are written once and then kept, so a first models.dev copy
        # is worth one bounded foreground fetch, off the loop and outside the
        # lock. Taken even with no Source yet, so a fresh install's first
        # Source usually finds it.
        await asyncio.to_thread(self._ensure_models_dev_copy)
        async with self._mutation_lock:
            previous = self.store.load()
            if not previous.vibey_supply_pending:
                return []
            config = self._clone_config(previous)
            if not self._seed_vibey(config):
                return []
            try:
                # An engine that is not up must not undo the seed: the config is
                # saved first, and the engine takes it on its next demand.
                await self._commit_synced(previous, config, rollback_on_sync_failure=False)
            except ModelHubError:
                if self.store.load().vibey_supply_pending:
                    raise
        await self._announce_vibey_seed()
        return [model.id for model in config.agents["vibey"].models]

    async def start_vibey_without_models(self) -> list[str]:
        """Start a seeded Vibey whose catalog is still empty on its starting model; the ids it took.

        A seed that found nothing describable leaves the catalog empty. The snapshot
        reconcile calls this, when a models.dev copy arrives and on its cadence, and
        only while Vibey's built-in Agent has no model, so whatever later makes a
        listed model describable (the copy, or a Source added since) starts a Vibey
        nothing was ever chosen for. A catalog a person emptied records its removals,
        so it is theirs and stays empty.
        """

        async with self._mutation_lock:
            previous = self.store.load()
            vibey = previous.agents["vibey"]
            if vibey.models or vibey.removed_model_ids:
                return []
            if previous.vibey_supply_pending:
                config = self._clone_config(previous)
                if not self._seed_vibey(config):
                    return []
                try:
                    # An engine that is not up must not undo the seed: the config is
                    # saved first, and the engine takes it on its next demand.
                    await self._commit_synced(previous, config, rollback_on_sync_failure=False)
                except ModelHubError:
                    if self.store.load().vibey_supply_pending:
                        raise
                seeded_ids = [model.id for model in config.agents["vibey"].models]
            else:
                starting = self._vibey_starting_model(previous)
                if starting is None:
                    return []
                config = self._clone_config(previous)
                config.agents["vibey"].models = [starting]
                try:
                    # As for the seed, an engine that is not up must not undo the start: the
                    # config is saved first, and the Agent still has to hear about it.
                    await self._commit_synced(previous, config, rollback_on_sync_failure=False)
                except ModelHubError:
                    if not self.store.load().agents["vibey"].models:
                        raise
                seeded_ids = [starting.id]
        await self._announce_vibey_seed()
        return seeded_ids

    def _ensure_models_dev_copy(self) -> None:
        """Fetch models.dev in the foreground, bounded, when no copy is cached.

        A foreground fetch already running is shared through the catalog's cache
        lock; a background refresh is not waited for. A failure leaves no copy.
        """

        from vibe.models_dev_catalog import load_models_dev_catalog

        try:
            if not self.models_dev_catalog():
                load_models_dev_catalog()
        except Exception as exc:  # noqa: BLE001 - optional metadata never fails a seed
            logger.info("Vibey seed has no models.dev metadata: %s", type(exc).__name__)

    @staticmethod
    def _rows_lacking_models_dev_limits(
        config: ModelHubConfig,
    ) -> list[tuple[BackendName, ModelHubBackendModelConfig]]:
        return [
            (backend, model)
            for backend in MODEL_HUB_BACKENDS
            for model in config.agents[backend].models
            if model.origin == "provider"
            and model.models_dev_id is None
            and (model.context_window is None or model.max_output_tokens is None)
        ]

    async def backfill_models_dev_limits(self) -> list[BackendName]:
        """Give provider rows written with no models.dev copy cached the limits one states.

        A provider row takes models.dev's description as it is written (see
        ``_provider_candidate``). Written before any copy was cached, by the
        picker or a seed, it has none, and an Agent budgets it with default
        limits. Once a copy describes its id, the row gets each limit it
        lacks and the ``models_dev_id`` they came from. A limit already set
        stands, and a row models.dev has described is not described again, so
        a limit its user cleared stays cleared. Built-in rows are their CLI's
        description and manual rows their user's; neither is filled. Returns
        the backends whose catalog changed.
        """

        config = self.store.load()
        wanted = {model.id for _backend, model in self._rows_lacking_models_dev_limits(config)}
        if not wanted:
            return []
        # The copy is parsed off the loop and outside the lock; the rows are
        # read again under it.
        listed_by = listed_by_subscriptions(config.sources)
        described = await asyncio.to_thread(self._models_dev_descriptions, sorted(wanted), listed_by)
        if not described:
            return []
        async with self._mutation_lock:
            if not self._reconcile_store_writable():
                return []
            previous = self.store.load()
            config = self._clone_config(previous)
            changed: list[BackendName] = []
            now_listed_by = listed_by_subscriptions(config.sources)
            for backend, model in self._rows_lacking_models_dev_limits(config):
                match = described.get(model.id)
                # Who lists it may have said who made it: if that changed meanwhile, the next pass asks again.
                if match is None or listed_by.get(model.id) != now_listed_by.get(model.id):
                    continue
                filled = False
                for field in ("context_window", "max_output_tokens"):
                    if getattr(model, field) is None and match[field] is not None:
                        setattr(model, field, match[field])
                        filled = True
                if filled:
                    model.models_dev_id = match["models_dev_id"]
                    if backend not in changed:
                        changed.append(backend)
            if not changed:
                return []
            await self._commit_synced(previous, config)
            for backend in changed:
                await self._refresh_backend_catalog(backend)
            return changed

    def _unadded_subscription_models(self, config: ModelHubConfig) -> Iterable[tuple[BackendName, str]]:
        # A native Source's stored rows include guesses; its CLI's answer fills the menu (_refresh_native_source).
        sources = {
            source.id: source for source in config.sources
            if source.kind == "subscription" and source.supply_channel == "hub"
        }
        for backend in _NATIVE_VENDOR_BACKENDS.values():
            agent = config.agents[backend]
            if agent.mode != "hub":
                continue
            excluded = {model.id for model in agent.models} | set(agent.removed_model_ids)
            for source_id in agent.sources.order:
                source = sources.get(source_id)
                if source is None or not self._eligible_for_agent(source, backend):
                    continue
                for model in source.models:
                    # Manual Source entries are user input, not part of the subscription's listing.
                    if model.provenance == "discovered" and not model.retired and model.id not in excluded:
                        excluded.add(model.id)
                        yield backend, model.id

    async def backfill_subscription_models(self) -> list[BackendName]:
        """Append newly listed first-party models as ordinary provider rows; never remove one."""
        config = self.store.load()
        wanted = {mid for _, mid in self._unadded_subscription_models(config)}
        if not wanted:
            return []
        listed_by = listed_by_subscriptions(config.sources)
        descriptions = await asyncio.to_thread(self._models_dev_descriptions, sorted(wanted), listed_by)
        matches = {mid: row for mid, row in descriptions.items() if _first_party_agent_model(row)}
        if not matches:
            return []
        async with self._mutation_lock:
            if not self._reconcile_store_writable():
                return []
            previous = self.store.load()
            config = self._clone_config(previous)
            changed: list[BackendName] = []
            now_listed_by = listed_by_subscriptions(config.sources)
            for backend, mid in self._unadded_subscription_models(config):
                match = matches.get(mid)
                if (
                    match is None
                    or listed_by.get(mid) != now_listed_by.get(mid)
                    or _NATIVE_VENDOR_BACKENDS.get(match["provider_id"]) != backend
                ):
                    continue
                candidate = self._provider_candidate(config, backend, mid, match)
                if candidate is not None:
                    config.agents[backend].models.append(candidate[0])
                    if backend not in changed:
                        changed.append(backend)
            if changed:
                await self._commit_synced(previous, config)
                for backend in changed:
                    await self._refresh_backend_catalog(backend)
            return changed

    def _effort_refused(self, source: ModelHubSourceConfig, model_id: str, request: Any) -> bool:
        """Whether this hop has negative evidence for the effort the request sends.

        Efforts are forwarded unchanged; a hop known to refuse one is not a
        candidate for this request (capability model §3.4). Every place that
        decides on candidates asks this one predicate, so the resolve loop and
        the recovery loop never disagree. Memory-only and lock-free: the store
        read its file at startup.
        """

        return self._refuses_effort(
            source, model_id, wire_effort(request, getattr(request, "protocol", "")), self.now(),
        )

    def _refuses_effort(
        self, source: ModelHubSourceConfig, model_id: str, token: Optional[str], now: datetime
    ) -> bool:
        """Whether this hop has negative evidence for the effort token a request sends; None sends none."""

        feature = EvidenceFeature.effort_or_none(token)
        if feature is None:
            return False
        return self.hosted_evidence().unsupported(source, model_id, feature)

    @staticmethod
    def _fast_mode_hop(
        backend: BackendName, resolution: ModelHubTurnResolution, catalog: FastModeCatalog,
    ) -> tuple[str, str] | None:
        """The Source and model a turn on this menu model would ask for its vendor's fast tier on, or None.

        The first candidate hop is the one a turn starts on; a fallback to a hop
        without the field runs at the standard tier. OpenCode's shared server
        names no turn on its requests, so its turns carry no Session's choice.
        """

        hop = next(
            (hop for hop in resolution.candidate_hops if hop.source is not None and hop.model_id is not None),
            None,
        )
        if hop is None:
            return None
        protocol = hop.source.protocol if backend == "vibey" else _FIXED_BACKEND_PROTOCOLS.get(backend)
        if catalog.body_for(hop.source, hop.model_id, protocol) is None:
            return None
        return hop.source.id, hop.model_id

    def _effort_menu(
        self, backend: BackendName, model: ModelHubBackendModelConfig, resolution: ModelHubTurnResolution, now: datetime
    ) -> dict:
        """Which of this menu model's efforts routing refuses now, in menu vocabulary (capability model §3.4).

        A tier is ``omitted`` when a request at it would end in
        ``effort_unsupported``: every hop the route would try or wait for refuses
        the token the backend sends for it, as ``_effort_refused`` decides for a
        request. A tier refused on some of those hops only is ``not_on`` their
        Sources.
        """

        hops = list(
            {
                (hop.source.id, hop.relay_selector.base if hop.relay_selector else hop.model_id): hop
                for hop in (*resolution.candidate_hops, *resolution.self_healing_hops(None))
                if hop.source is not None and hop.model_id is not None
            }.values()
        )
        omitted: list[str] = []
        not_on: dict[str, list[str]] = {}
        if not hops:
            return {"omitted": omitted, "not_on": not_on}
        # One request carries one token to every hop it may try: the one the backend writes for the hop it builds
        # the request on, the first. ``_effort_refused`` reads that same token from the request.
        primary = hops[0]
        tokens = {
            effort: _sent_effort(backend, primary.source, primary.model_id, effort)
            for effort in model.reasoning_efforts
        }
        for effort, token in tokens.items():
            refusing = []
            for hop in hops:
                family = hop.relay_selector
                target = family.target(effort) if family else hop.model_id
                if target is None or self._refuses_effort(hop.source, target, token, now):
                    refusing.append(hop.source.id)
            if refusing and len(refusing) == len(hops):
                omitted.append(effort)
            elif refusing:
                not_on[effort] = list(dict.fromkeys(refusing))
        menu = {"omitted": omitted, "not_on": not_on}
        if (
            backend == "vibey"
            and primary.source.kind == "api_key"
            and primary.source.vendor == "gemini"
            and primary.source.protocol == "google"
            and primary.relay_selector is None
        ):
            # Prefer the declared spelling matching the level/budget; otherwise keep the first.
            # No token means no known control, not evidence that two custom values are equivalent.
            representatives: dict[str, str] = {}
            for effort, token in tokens.items():
                if token is not None and (token not in representatives or effort == token):
                    representatives[token] = effort
            aliases = {effort: representatives[token] for effort, token in tokens.items()
                       if token is not None and effort != representatives[token]}
            if aliases:
                menu["aliases"] = aliases
        return menu

    async def _effort_capable_hop_may_recover(
        self, backend: str, model_id: str, supply_channel: Any, request: Any
    ) -> bool:
        """Whether a temporarily blocked hop of this route does not refuse the request's effort."""

        config = self.store.load()
        resolution = self._invocation_resolution(
            config, cast(BackendName, backend), model_id, supply_channel, request=request,
            unavailable_source_ids=await self._read_unavailable_native_sources(config, backend),
        )
        return any(
            hop.source is not None
            and hop.model_id is not None
            and not self._effort_refused(hop.source, hop.model_id, request)
            for hop in resolution.self_healing_hops(supply_channel)
        )

    async def set_agent_mode(self, backend: str, mode: object) -> dict:
        if mode not in {"hub", "direct"} or (backend == "vibey" and mode != "hub"):
            raise ModelHubError("mode_switch_blocked")

        # A mode is a launch input like any other: running work finishes in the
        # mode it started in, and each runtime moves at its next turn, so the
        # switch interrupts nothing. The gateway keeps serving a Hub turn that
        # was admitted before a switch to Direct. Mode-only consent never
        # imports a login: native auth stays native beside the Hub, where the
        # migration dialog can still take it over later.
        name = cast(BackendName, backend)
        async with self._migration_lock:
            async with self._mutation_lock:
                previous = self.store.load()
                agent = self._agent(previous, backend)
                unavailable = frozenset()
                if agent.mode == mode:
                    if mode == "hub":
                        unavailable = await self._read_unavailable_native_sources(previous, backend)
                    # A committed switch is applied only once the runtime has
                    # adopted it; a retry of the same mode finishes that.
                    if name not in self._pending_builtin_catalog_refresh:
                        return self._agent_payload(previous, agent, unavailable_source_ids=unavailable)
                    committed = previous
                else:
                    try:
                        if mode == "hub" and await self._native_config_blocks_launch(previous, backend):
                            raise ModelHubError("mode_switch_blocked", status=409)
                        config = self._clone_config(previous)
                        self._agent(config, backend).mode = mode
                        if mode == "hub":
                            self._carry_agent_selections(config, name)
                            unavailable = await self._read_unavailable_native_sources(config, backend)
                        await self._commit_synced(previous, config)
                    except (TakeoverStateError, OSError):
                        raise ModelHubError("mode_switch_blocked", status=409) from None
                    committed = self.store.load()
                    self._pending_builtin_catalog_refresh.add(name)
            await self._refresh_backend_catalog(name)
            self._pending_builtin_catalog_refresh.discard(name)
            return self._agent_payload(committed, self._agent(committed, backend), unavailable_source_ids=unavailable)

    async def reorder_agent_chains(
        self,
        backend: str,
        order: object = _REORDER_ORDER_UNSET,
        *,
        force: bool = False,
        confirmed_remove_hops: object = None,
        confirmed_interruptions: object = None,
    ) -> dict:
        if order is _REORDER_ORDER_UNSET:
            return await self.read_agent_sources(backend, for_picker=False)
        return await self.set_agent_sources(backend, {
            "order": order,
            "force": force,
            "would_remove_hops": confirmed_remove_hops,
            "would_interrupt": confirmed_interruptions,
        })

    @classmethod
    def _parse_backend_catalog_models(
        cls,
        backend: str,
        payload: object,
    ) -> list[ModelHubBackendModelConfig]:
        if backend not in MODEL_HUB_BACKENDS:
            raise ModelHubError("mapping_target_unavailable")
        if not isinstance(payload, list):
            raise ModelHubError("backend_model_catalog_invalid")
        rows: list[ModelHubBackendModelConfig] = []
        for item in payload:
            # A caller may echo the candidate projection. Provenance describes
            # the lookup, not the stored backend row (which keeps models_dev_id).
            if isinstance(item, dict):
                item = {k: v for k, v in item.items() if k not in {"match_kind", "family_id", "family_efforts", "family_default", "selectable"}}
            if backend == "claude" and isinstance(item, dict) and item.get("id") == "default":
                raise ModelHubError("backend_model_id_invalid")
            try:
                model = ModelHubBackendModelConfig.from_payload(item)
            except (TypeError, ValueError) as exc:
                raise ModelHubError("backend_model_catalog_invalid") from exc
            if backend == "opencode" and model.native_protocol is None:
                raise ModelHubError("backend_model_catalog_invalid")
            if backend != "opencode" and model.native_protocol is not None:
                raise ModelHubError("backend_model_catalog_invalid")
            rows.append(model)
        if len({model.id for model in rows}) != len(rows):
            raise ModelHubError("backend_model_duplicate")
        return rows

    @staticmethod
    def _backend_model_admission_error(
        backend: BackendName,
        model_id: str,
    ) -> str | None:
        return backend_model_admission_error(backend, model_id)

    @staticmethod
    def _parse_expected_suppliers(
        payload: object,
        caller_added_model_ids: Iterable[str],
    ) -> dict[str, list[dict[str, str]]]:
        if payload is None:
            return {}
        if not isinstance(payload, dict):
            raise ModelHubError("backend_model_catalog_invalid")
        caller_added = set(caller_added_model_ids)
        parsed: dict[str, list[dict[str, str]]] = {}
        for model_id, suppliers in payload.items():
            if (
                not isinstance(model_id, str)
                or model_id not in caller_added
                or not isinstance(suppliers, list)
            ):
                raise ModelHubError("backend_model_catalog_invalid")
            projected: list[dict[str, str]] = []
            for supplier in suppliers:
                if (
                    not isinstance(supplier, dict)
                    or set(supplier) != {"source_id", "model_id"}
                    or not isinstance(supplier.get("source_id"), str)
                    or not supplier["source_id"]
                    or not isinstance(supplier.get("model_id"), str)
                    or not supplier["model_id"]
                ):
                    raise ModelHubError("backend_model_catalog_invalid")
                projected.append(
                    {
                        "source_id": supplier["source_id"],
                        "model_id": supplier["model_id"],
                    }
                )
            if len(
                {(item["source_id"], item["model_id"]) for item in projected}
            ) != len(projected):
                raise ModelHubError("backend_model_catalog_invalid")
            parsed[model_id] = projected
        return parsed

    def _project_expected_suppliers(
        self,
        config: ModelHubConfig,
        backend: BackendName,
        model_ids: Iterable[str],
    ) -> dict[str, list[dict[str, str]]]:
        return {
            model_id: [
                {"source_id": hop.source_id, "model_id": hop.model_id}
                for hop in self._matching_menu_model_hops(
                    config,
                    backend,
                    model_id,
                )
            ]
            for model_id in model_ids
        }

    async def _refresh_backend_catalog(self, backend: BackendName) -> None:
        if self.backend_catalog_changed is None:
            return
        try:
            await self.backend_catalog_changed(backend)
        except ModelHubError:
            raise
        except Exception as exc:
            raise ModelHubError("engine_down", status=503) from exc

    @staticmethod
    def _insert_builtin_model(
        agent: ModelHubAgentSupplyConfig,
        model: ModelHubBackendModelConfig,
        builtin_order: tuple[str, ...],
    ) -> None:
        """Place a new built-in relative to built-ins already in the menu."""

        snapshot_index = builtin_order.index(model.id)
        positions = {item.id: index for index, item in enumerate(agent.models)}
        following = next(
            (
                positions[model_id]
                for model_id in builtin_order[snapshot_index + 1 :]
                if model_id in positions
            ),
            None,
        )
        if following is not None:
            agent.models.insert(following, model)
            return
        preceding = next(
            (
                positions[model_id] + 1
                for model_id in reversed(builtin_order[:snapshot_index])
                if model_id in positions
            ),
            None,
        )
        agent.models.insert(
            preceding if preceding is not None else len(agent.models),
            model,
        )

    def _apply_builtin_reconcile(
        self,
        config: ModelHubConfig,
        snapshots: Mapping[str, Mapping[str, Any]],
    ) -> list[BackendName]:
        changed: list[BackendName] = []
        for backend in ("claude", "codex"):
            agent = config.agents[backend]
            raw_snapshot = snapshots.get(backend, {})
            snapshot: list[ModelHubBackendModelConfig] = []
            for item in raw_snapshot.get("models", []):
                display_name, reasoning_efforts = _storable_backend_model_metadata(
                    item.get("display_name"),
                    item.get("reasoning_efforts"),
                )
                admitted = admissible_backend_model(
                    cast(BackendName, backend),
                    item.get("id"),
                    {
                        "origin": "builtin",
                        "display_name": display_name,
                        "reasoning_efforts": reasoning_efforts,
                    },
                )
                if admitted is not None:
                    snapshot.append(admitted)
            builtin_order = tuple(model.id for model in snapshot)
            present = {model.id for model in agent.models}
            removed = set(agent.removed_model_ids)
            touched = False
            # Earlier releases stored a Claude row's native ` [1M]` suffix as its
            # name (see `builtin_display_name`); give those rows back their id.
            if backend in snapshots:
                for model in agent.models:
                    if (
                        model.origin == "builtin"
                        and model.display_name is not None
                        and builtin_display_name(backend, model.id, model.display_name) is None
                    ):
                        model.display_name = None
                        touched = True
            for model in snapshot:
                model_id = model.id
                if model_id in present or model_id in removed:
                    continue
                self._insert_builtin_model(
                    agent,
                    model,
                    builtin_order,
                )
                present.add(model_id)
                touched = True
            if touched:
                changed.append(cast(BackendName, backend))
        return changed

    def _builtin_snapshots(
        self,
        backends: Iterable[BackendName] = ("claude", "codex"),
    ) -> dict[str, dict[str, Any]]:
        from vibe.backend_model_catalog import backend_builtin_snapshot

        return {
            backend: backend_builtin_snapshot(
                backend,
                cli_installed=self._cli_present(backend),
            )
            for backend in backends
            if backend != "opencode"
        }

    def _reconcile_store_writable(self) -> bool:
        try:
            self._ensure_config_writable()
        except ModelHubError as exc:
            if exc.code != "config_recovery":
                raise
            return False
        return True

    @staticmethod
    def _builtin_snapshot_generation(snapshot: Mapping[str, Any]) -> str:
        generation = snapshot.get("generation")
        if isinstance(generation, str) and generation:
            return generation
        content = {
            "complete": snapshot.get("complete") is True,
            "models": snapshot.get("models", []),
        }
        return hashlib.sha256(
            json.dumps(
                content,
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode()
        ).hexdigest()

    def _builtin_rank(self) -> Callable[[str], int | None]:
        """A model's place in the built-in menus, or ``None`` when neither knows it."""

        ranks: dict[str, int] = {}
        # Every native CLI's bundled menu; one without a menu (OpenCode) lists nothing.
        for backend in sorted(MODEL_HUB_NATIVE_BACKENDS):
            for index, item in enumerate(self._current_builtin_models(cast(BackendName, backend))):
                model_id = item.get("id")
                if isinstance(model_id, str):
                    ranks.setdefault(model_id, index)
        return lambda model_id: ranks.get(model_id, ranks.get(model_id.rsplit("/", 1)[-1]))

    def _flagship_first(self, model_ids: Iterable[str]) -> list[str]:
        """``model_ids`` with the models the built-in menus know first, newest first.

        Claude Code's and Codex's bundled menus already list each vendor's models
        flagship first; a model's place there is its rank, matched on the bare id
        a gateway prefix may carry. Models neither menu knows keep their order,
        after the ranked ones, and ranked models from two vendors tie on rank and
        keep their order too.
        """

        rank = self._builtin_rank()
        ordered = list(dict.fromkeys(model_ids))
        positions = {model_id: index for index, model_id in enumerate(ordered)}
        return sorted(
            ordered,
            key=lambda model_id: (
                rank(model_id) is None,
                rank(model_id) or 0,
                positions[model_id],
            ),
        )

    def _current_builtin_models(
        self,
        backend: BackendName,
    ) -> list[dict[str, Any]]:
        cached = self._builtin_snapshot_cache.get(backend)
        if cached is not None:
            return cached
        if backend == "opencode":
            return []
        from vibe.backend_model_catalog import backend_builtin_models

        return backend_builtin_models(backend)

    async def reconcile_source_reasoning_tiers(self) -> list[tuple[str, str]]:
        """Derive saved Source tiers again by the current ladder, once at startup; the (Source, model) pairs it changed.

        Rows an earlier build derived keep its rules until discovery revisits
        them: 3.2.0 found no catalog row for a snapshot id and declared the whole
        protocol default list for Opus 4.6. ``rederive_persisted_tiers`` decides
        which rows are derived again, and an agent's provider rows that still hold
        what those rows gave follow them. The result is saved once, so a later
        start changes nothing.
        """

        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            catalog_efforts_by_model = bundled_catalog_wire_efforts_by_model()
            changed: list[tuple[str, str]] = []
            for source in config.sources:
                for model in source.models:
                    resolution = rederive_persisted_tiers(
                        protocol=source.protocol,
                        model_id=model.id,
                        efforts=model.reasoning_efforts,
                        source=model.reasoning_efforts_source,
                        catalog_efforts_by_model=catalog_efforts_by_model,
                    )
                    if resolution is None or (
                        list(resolution.efforts) == list(model.reasoning_efforts)
                        and resolution.source == model.reasoning_efforts_source
                    ):
                        continue
                    model.reasoning_efforts = list(resolution.efforts)
                    model.reasoning_efforts_source = resolution.source
                    changed.append((source.id, model.id))
            if changed:
                # A provider row in an agent's list took its tiers from its suppliers' Source rows when it was added,
                # and a hop offers only the tiers its row lists (Vibey sends no other). A row that still holds what
                # its suppliers gave follows them; one that holds anything else was set apart and stays.
                for backend, agent in config.agents.items():
                    for row in agent.models:
                        if row.origin != "provider":
                            continue
                        before = self._candidate_suppliers(previous, backend, row.id)[2]
                        after = self._candidate_suppliers(config, backend, row.id)[2]
                        if after != before and list(row.reasoning_efforts) == before:
                            row.reasoning_efforts = after
            if changed and self._reconcile_store_writable():
                await self._commit_synced(previous, config)
                return changed
            return []

    async def reconcile_builtin_models(
        self,
        backends: Iterable[BackendName] = ("claude", "codex"),
        *,
        notify: bool = True,
    ) -> list[BackendName]:
        async with self._mutation_lock:
            selected_backends = tuple(backends)
            previous = self.store.load()
            snapshots = self._builtin_snapshots(selected_backends)
            store_writable = self._reconcile_store_writable()
            changed_snapshots = {
                backend: snapshot
                for backend, snapshot in snapshots.items()
                if store_writable
                if self._builtin_snapshot_generations.get(
                    cast(BackendName, backend)
                )
                != self._builtin_snapshot_generation(snapshot)
            }
            self._builtin_snapshot_cache.update(
                {
                    cast(BackendName, backend): list(snapshot.get("models", []))
                    for backend, snapshot in snapshots.items()
                }
            )
            changed: list[BackendName] = []
            if changed_snapshots:
                config = self._clone_config(previous)
                changed = self._apply_builtin_reconcile(config, changed_snapshots)
                if changed:
                    try:
                        await self._commit_synced(previous, config)
                    except ModelHubError as exc:
                        if exc.code != "config_recovery":
                            raise
                        return []
                self._builtin_snapshot_generations.update(
                    {
                        cast(BackendName, backend): self._builtin_snapshot_generation(
                            snapshot
                        )
                        for backend, snapshot in changed_snapshots.items()
                    }
                )
                if notify:
                    self._pending_builtin_catalog_refresh.update(changed)
            if notify:
                pending = tuple(
                    backend
                    for backend in selected_backends
                    if backend in self._pending_builtin_catalog_refresh
                    and store_writable
                )
                for backend in pending:
                    await self._refresh_backend_catalog(backend)
                    self._pending_builtin_catalog_refresh.discard(backend)
            return changed

    async def set_agent_models(
        self,
        backend: str,
        baseline: object,
        models: object,
        *,
        expected_suppliers: object = None,
        renames: object = ...,
        force: bool = False,
        confirmed_remove_hops: object = None,
        confirmed_interruptions: object = None,
    ) -> dict:
        registered = await self.picker_registrations() if expected_suppliers else None
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            agent = self._agent(config, backend)
            baseline_models = self._parse_backend_catalog_models(
                backend,
                baseline,
            )
            desired_models = self._parse_backend_catalog_models(
                backend,
                models,
            )

            # Re-key the staged catalog AND optimistic baseline before ordinary list merging.
            # Consequently this identity change is neither an addition nor a guarded removal.
            moves = {} if renames is ... else renames
            if not isinstance(moves, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in moves.items()):
                raise ModelHubError("backend_model_conflict", status=409)
            if len(set(moves.values())) != len(moves) or set(moves).intersection(moves.values()):
                raise ModelHubError("backend_model_conflict", status=409)
            # An echoed picker order isn't an edit. Restore the stored order before
            # optimistic comparisons, including when a row is renamed or removed.
            originals = {row.id: row for row in agent.models if row.origin == "provider"}
            drafts = {row.id: row for row in desired_models}
            for row in baseline_models:
                original = originals.get(row.id)
                if original is None or row.reasoning_efforts != ordered_efforts(original.reasoning_efforts):
                    continue
                edited = drafts.get(moves.get(row.id, row.id))
                if edited is not None and edited.reasoning_efforts == row.reasoning_efforts:
                    edited.reasoning_efforts = original.reasoning_efforts
                row.reasoning_efforts = original.reasoning_efforts
            if moves:
                current = {row.id: row for row in agent.models}
                base = {row.id: row for row in baseline_models}
                desired_ids = {row.id for row in desired_models}
                for old, new in moves.items():
                    if (
                        old not in base or current.get(old) != base[old]
                        or new in base or new in current or new in agent.routes
                        or old in desired_ids or new not in desired_ids
                    ):
                        raise ModelHubError("backend_model_conflict", status=409)
                    if self._catalog_model_payload(current[old])["locked"]:
                        raise ModelHubError("backend_model_locked", status=409)
                    refusal = self._backend_model_admission_error(cast(BackendName, backend), new)
                    if refusal:
                        raise ModelHubError(refusal)
                    if old in agent.routes:
                        agent.routes[new] = agent.routes.pop(old)
                    if old not in agent.removed_model_ids:
                        # Suppression belongs to the vacated identity, not the row's origin.
                        # A built-in can have been removed and then manually re-added.
                        agent.removed_model_ids.append(old)
                agent.removed_model_ids = [mid for mid in agent.removed_model_ids if mid not in moves.values()]
                agent.models = [replace(row, id=moves[row.id]) if row.id in moves else row for row in agent.models]
                baseline_models = [replace(row, id=moves[row.id]) if row.id in moves else row for row in baseline_models]
            current_by_id = {model.id: model for model in agent.models}
            baseline_by_id = {model.id: model for model in baseline_models}
            desired_by_id = {model.id: model for model in desired_models}
            caller_added_model_ids = [
                model.id
                for model in desired_models
                if model.id not in baseline_by_id
            ]
            parsed_expected_suppliers = self._parse_expected_suppliers(
                expected_suppliers,
                caller_added_model_ids,
            )
            agent_backend = cast(BackendName, backend)
            builtin_ids = {
                item["id"]
                for item in self._current_builtin_models(agent_backend)
            }
            for model_id in desired_by_id.keys() - current_by_id.keys():
                admission_error = self._backend_model_admission_error(
                    agent_backend,
                    model_id,
                )
                if admission_error == "backend_model_id_invalid":
                    raise ModelHubError(admission_error)
            # Two different refusals, and they are separate codes because they
            # name different next steps. Forging `builtin` is a claim about a
            # model this backend publishes, and the way out is to drop the row.
            # Rewriting a saved row's origin is a claim about a row that already
            # exists, and the way out is to EDIT that row instead of removing it
            # and adding it again — advice the built-in wording cannot carry, and
            # which the merged code left unsayable on a backend like OpenCode
            # whose built-in snapshot is empty by construction.
            for model_id, desired in desired_by_id.items():
                trusted = current_by_id.get(model_id) or baseline_by_id.get(model_id)
                if trusted is None:
                    if desired.origin == "builtin" and model_id not in builtin_ids:
                        raise ModelHubError("backend_model_locked", status=409)
                elif desired.origin != trusted.origin:
                    # `origin` records how a row was FIRST created, so a saved
                    # row keeps its own answer however often it is re-filled.
                    raise ModelHubError(
                        "backend_model_origin_immutable",
                        status=409,
                    )
            for model_id in desired_by_id.keys() - current_by_id.keys():
                admission_error = self._backend_model_admission_error(
                    agent_backend,
                    model_id,
                )
                if admission_error is not None:
                    raise ModelHubError(admission_error)
            projections = self._project_expected_suppliers(
                registered_picker_config(config, registered) if agent.mode == "hub" else config,
                agent_backend,
                parsed_expected_suppliers,
            )
            changed_suppliers = {
                model_id: projections[model_id]
                for model_id, expected in parsed_expected_suppliers.items()
                if projections[model_id] != expected
            }
            if changed_suppliers:
                raise ModelHubError(
                    "candidate_suppliers_changed",
                    status=409,
                    data={"changed": changed_suppliers},
                )
            merged_by_id = dict(current_by_id)

            removed_hops: list[dict] = []
            removed_model_ids = [
                model.id
                for model in baseline_models
                if model.id not in desired_by_id and model.id in current_by_id
            ]
            removed_model_id_set = set(removed_model_ids)
            for model_id in removed_model_ids:
                route = effective_model_route(config, agent_backend, model_id)
                current = current_by_id.get(model_id)
                if current is not None and current != baseline_by_id[model_id]:
                    raise ModelHubError("backend_model_conflict", status=409)
                if route.hops:
                    removed_hops.extend(
                        {
                            "backend": backend,
                            "menu_model": model_id,
                            "source_id": hop.source_id,
                            "model_id": hop.model_id,
                            "position": position,
                        }
                        for position, hop in enumerate(route.hops, start=1)
                    )
                merged_by_id.pop(model_id, None)
                agent.routes.pop(model_id, None)
                if model_id not in agent.removed_model_ids:
                    agent.removed_model_ids.append(model_id)

            agent.models = [
                model
                for model in agent.models
                if model.id not in removed_model_id_set
            ]

            for model_id, desired in desired_by_id.items():
                baseline_model = baseline_by_id.get(model_id)
                current = current_by_id.get(model_id)
                if baseline_model is None:
                    if current is not None and current != desired:
                        raise ModelHubError("backend_model_conflict", status=409)
                    merged_by_id[model_id] = desired
                    continue
                if current is None:
                    if desired != baseline_model:
                        raise ModelHubError("backend_model_conflict", status=409)
                    continue
                if (
                    desired != baseline_model
                    and current != baseline_model
                    and current != desired
                ):
                    raise ModelHubError("backend_model_conflict", status=409)
                if desired != baseline_model:
                    merged_by_id[model_id] = desired

            baseline_survivors = [
                model.id for model in baseline_models if model.id in desired_by_id
            ]
            desired_existing = [
                model.id for model in desired_models if model.id in baseline_by_id
            ]
            desired_order = [model.id for model in desired_models]
            appended_order = [
                *baseline_survivors,
                *(
                    model.id
                    for model in desired_models
                    if model.id not in baseline_by_id
                ),
            ]
            order_changed = (
                baseline_survivors != desired_existing
                or desired_order != appended_order
            )
            concurrent_ids = [
                model.id
                for model in agent.models
                if model.id not in baseline_by_id and model.id not in desired_by_id
            ]
            if order_changed:
                ordered_ids = [
                    model.id for model in desired_models if model.id in merged_by_id
                ]
                ordered_ids.extend(
                    model_id
                    for model_id in concurrent_ids
                    if model_id in merged_by_id and model_id not in ordered_ids
                )
            else:
                ordered_ids = [
                    model.id for model in agent.models if model.id in merged_by_id
                ]
                for model in desired_models:
                    if model.id not in ordered_ids and model.id in merged_by_id:
                        ordered_ids.append(model.id)
            agent.models = [merged_by_id[model_id] for model_id in ordered_ids]
            if agent.backend == "vibey" and config.vibey_supply_pending and (
                agent.models or agent.removed_model_ids
            ):
                config.vibey_supply_pending = False
                for source in config.sources:
                    self._apply_source_placement(config, source, ("vibey",))
            for model_id in caller_added_model_ids:
                if model_id in agent.removed_model_ids:
                    agent.removed_model_ids = [
                        removed_id
                        for removed_id in agent.removed_model_ids
                        if removed_id != model_id
                    ]
            if agent.backend == "opencode":
                agent.menu = ModelHubMenuConfig(
                    view=agent.menu.view if agent.menu else "featured",
                    checked=list(ordered_ids),
                )
            # The guard plans against the complete staged catalog, including the
            # rows this same save adds, edits and reorders: a removed row's Agent
            # may run on one of them afterwards. A save that conflicts has
            # already refused above, so it never asks a confirmation for nothing.
            interrupted = self._removed_agent_models(
                previous,
                config,
                agent_backend,
                removed_model_id_set,
            )
            self._require_guard_plan(
                force=force,
                confirmed_remove_hops=confirmed_remove_hops,
                confirmed_interruptions=confirmed_interruptions,
                would_remove_hops=removed_hops,
                would_interrupt=interrupted,
                error="backend_model_in_route",
            )
            if moves:
                # Validate the entire prospective document and recovery gate before the SQLite commit.
                # A failed file replacement leaves the old catalog retryable: the same SQL is a no-op.
                from storage.model_selection_rename import SelectionChanged, rename_selections

                prior_menu_ids = (
                    frozenset(row.id for row in previous.agents[backend].models)
                    if backend == "opencode" and previous.agents[backend].mode == "hub" else None
                )
                # An old provider-qualified spelling can name a different moved row.
                # Such a destination is ambiguous on a retry after SQLite commits.
                if prior_menu_ids is not None and any(
                    (resolved := opencode_menu_model_id(new, prior_menu_ids)) in prior_menu_ids and resolved != old
                    for old, new in moves.items()
                ):
                    raise ModelHubError("backend_model_conflict", status=409)

                def move_selections() -> None:
                    canonical = config.revalidated()
                    self._ensure_config_writable()
                    self._permitted_takeover(canonical)
                    rename_selections(backend, moves, opencode_menu_ids=prior_menu_ids)

                try:
                    await run_owned_in_thread(move_selections)
                except SelectionChanged:
                    # Concurrent SQLite writes exhausted the bounded replans.
                    # The catalog baseline is still valid; retry the same draft.
                    raise ModelHubError("backend_model_store_busy", status=503) from None
            # SQLite selections now refer to the new catalog. Engine sync failure
            # must not roll the file back over them; reconcile on next demand.
            await self._commit_synced(previous, config, rollback_on_sync_failure=not moves)
            await self._refresh_backend_catalog(cast(BackendName, backend))
        # A save reply also refreshes the picker. Use the same post-sync read
        # as GET, outside the mutation lock, not an unfiltered catalog echo.
        result = {"agent": await self.read_agent_sources(backend)}
        if removed_hops or interrupted:
            result["removed_hops"] = removed_hops
            result["interrupted"] = interrupted
        return result

    @staticmethod
    def models_dev_matches(
        query: object,
        *,
        refresh_if_stale: bool = False,
    ) -> list[dict]:
        if not isinstance(query, str) or not query.strip():
            raise ModelHubError("mapping_target_unavailable")
        from vibe.models_dev_catalog import search_models_dev

        try:
            return search_models_dev(query, refresh_if_stale=refresh_if_stale)
        except (OSError, RuntimeError, ValueError):
            raise ModelHubError("models_dev_unavailable", status=502) from None

    @staticmethod
    def _validated_reasoning_efforts(
        model: ModelHubModelConfig,
        value: object,
    ) -> list[str]:
        try:
            validated = ModelHubModelConfig.from_payload(
                {
                    **model.to_payload(),
                    "reasoning_efforts": value,
                    "reasoning_efforts_source": (
                        "user" if isinstance(value, list) and value else None
                    ),
                }
            )
        except ValueError:
            raise ModelHubError("mapping_target_unavailable") from None
        return validated.reasoning_efforts

    @staticmethod
    def _raise_if_reasoning_tiers_managed(model: ModelHubModelConfig) -> None:
        managed_source = model.reasoning_efforts_source
        if managed_source not in {"upstream", "catalog"}:
            return
        raise ModelHubError(
            "source_model_tiers_managed",
            status=409,
            detail=f"settings.models.sourceDetail.tiers.managed.{managed_source}",
            data={"reasoning_efforts_source": managed_source},
        )

    @staticmethod
    def _apply_reasoning_tier_ladder(
        source: ModelHubSourceConfig,
        model: ModelHubModelConfig,
    ) -> None:
        resolution = resolve_reasoning_tiers(
            protocol=source.protocol,
            model_id=model.id,
            existing_efforts=model.reasoning_efforts,
            existing_source=model.reasoning_efforts_source,
        )
        model.reasoning_efforts = list(resolution.efforts)
        model.reasoning_efforts_source = resolution.source

    async def add_custom_model(self, source_id: object, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ModelHubError("source_not_found", status=404)
        model_id = canonical_model_id(payload.get("model_id"))
        display_name = payload.get("display_name")
        reasoning_efforts = payload.get("reasoning_efforts")
        if model_id is None or contains_credential_material(model_id):
            raise ModelHubError("mapping_target_unavailable")
        if display_name is not None and (
            not isinstance(display_name, str) or contains_credential_material(display_name)
        ):
            raise ModelHubError("mapping_target_unavailable")
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            source = self._source(config, str(source_id or ""))
            if source.protocol == "search":
                raise ModelHubError("mapping_target_unavailable")
            existing = next((model for model in source.models if model.id == model_id), None)
            if existing is None:
                model = ModelHubModelConfig(
                    id=model_id,
                    display_name=display_name,
                    provenance="manual",
                    discovered_at=None,
                )
                model.reasoning_efforts = self._validated_reasoning_efforts(
                    model,
                    reasoning_efforts,
                )
                model.reasoning_efforts_source = (
                    "user" if model.reasoning_efforts else None
                )
                self._apply_reasoning_tier_ladder(source, model)
                source.models.append(model)
            elif existing.provenance == "discovered":
                raise ModelHubError("source_model_managed_upstream", status=409)
            else:
                self._raise_if_reasoning_tiers_managed(existing)
                existing.display_name = display_name
                existing.reasoning_efforts = self._validated_reasoning_efforts(
                    existing,
                    reasoning_efforts,
                )
                existing.reasoning_efforts_source = (
                    "user" if existing.reasoning_efforts else None
                )
                self._apply_reasoning_tier_ladder(source, existing)
            await self._commit_synced(previous, config)
            return self._source_payload(source)

    async def update_model_reasoning_efforts(
        self,
        source_id: object,
        model_id: object,
        payload: object,
    ) -> dict:
        if not isinstance(model_id, str) or not model_id or not isinstance(payload, dict):
            raise ModelHubError("mapping_target_unavailable")
        if set(payload) != {"reasoning_efforts"}:
            raise ModelHubError("mapping_target_unavailable")
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            source = self._source(config, str(source_id or ""))
            model = next((item for item in source.models if item.id == model_id), None)
            if model is None:
                raise ModelHubError("mapping_target_unavailable", status=404)
            self._raise_if_reasoning_tiers_managed(model)
            model.reasoning_efforts = self._validated_reasoning_efforts(
                model,
                payload["reasoning_efforts"],
            )
            model.reasoning_efforts_source = (
                "user" if model.reasoning_efforts else None
            )
            await self._commit_synced(previous, config)
            return self._source_payload(source)

    async def delete_custom_model(
        self,
        source_id: object,
        model_id: object,
        *,
        force: bool = False,
        confirmed_remove_hops: object = None,
        confirmed_interruptions: object = None,
    ) -> dict:
        if not isinstance(model_id, str) or not model_id:
            raise ModelHubError("mapping_target_unavailable")
        async with self._mutation_lock:
            previous = self.store.load()
            config = self._clone_config(previous)
            source = self._source(config, str(source_id or ""))
            model = next((item for item in source.models if item.id == model_id), None)
            if model is None:
                raise ModelHubError("mapping_target_unavailable", status=404)
            retired_hops = [
                item for item in self._effective_hop_refs(previous)
                if model.provenance == "discovered" and item["source_id"] == source.id and item["model_id"] == model_id
            ]
            if model.provenance == "discovered":
                model.retired = True
            else:
                source.models = [
                    item
                    for item in source.models
                    if item.id != model_id
                ]
            retired_hops = [
                item for item in retired_hops if model_id not in relay_families(source, item["backend"])
            ]
            invalidated = (
                self._invalidated_route_hops(config, source.id)
                if not source_supports_passthrough(source)
                else []
            )
            self._prune_invalidated_route_hops(config, [*retired_hops, *invalidated])
            removed_hops = self._removed_effective_hops(previous, config)
            removed_hops.extend(item for item in retired_hops if item not in removed_hops)
            removed_hops.extend(item for item in invalidated if item not in removed_hops)
            unavailable = await self._read_unavailable_native_sources(previous, required=True)
            would_interrupt = self._introduced_interruptions(previous, config, unavailable)
            self._require_guard_plan(
                force=force,
                confirmed_remove_hops=confirmed_remove_hops,
                confirmed_interruptions=confirmed_interruptions,
                would_remove_hops=removed_hops,
                would_interrupt=would_interrupt,
                error=(
                    "source_model_in_route_chain"
                    if removed_hops
                    else "source_last_supplier"
                ),
            )
            if model.provenance == "manual" and any(spec.id == model_id for spec in provider_image_models(source.vendor)):
                # Manual rows leave no tombstone. Forget this pair's success before dropping the row so
                # upgrade compatibility cannot treat an explicit removal as an upstream omission.
                await self._clear_evidence(
                    previous,
                    lambda record: (record.source_id, record.model_id, record.feature) == (source.id, model_id, IMAGE_CALL),
                    status="verified",
                )
            await self._commit_synced(previous, config)
            return {
                "source": self._source_payload(source),
                "removed_hops": removed_hops,
                "interrupted": would_interrupt,
            }

    async def reauth_source(self, source_id: str, payload: object) -> dict:
        if (
            not isinstance(payload, dict)
            or set(payload) - {"acknowledge_irreversible"}
            or payload.get("acknowledge_irreversible") is not True
        ):
            raise ModelHubError("reauth_confirmation_required", status=409)

        from core.backend_restart import NativeCredentialLease, NativeMigrationBlockedError

        source = self._source(self.store.load(), source_id)
        if source.supply_channel != "native_cli":
            return await self._reauth_subscription(source_id)
        # The sign-in takes the credential itself, but under the lock, where nothing should wait for a listing's CLI.
        try:
            async with NativeCredentialLease((_NATIVE_VENDOR_BACKENDS[source.vendor],)).reserved():
                return await self._reauth_subscription(source_id)
        except NativeMigrationBlockedError:
            raise ModelHubError("migration_native_busy", status=409) from None

    async def _reauth_subscription(self, source_id: str) -> dict:
        from core.backend_restart import NativeMigrationBlockedError
        from vibe.native_oauth_store import NativeOAuthError

        try:
            await await_owned_task(asyncio.create_task(
                prepare_takeover_reauthentication(self, source_id),
                name="model-hub-takeover-reauthentication",
            ))
        except NativeMigrationBlockedError:
            raise ModelHubError("migration_native_busy", status=409) from None
        except (MigrationConflictError, TakeoverStateError, NativeOAuthError, OSError):
            raise ModelHubError("migration_recovery_pending", status=409) from None

        async with self._mutation_lock:
            config = self.store.load()
            source = self._source(config, source_id)
            if source.kind != "subscription":
                raise ModelHubError("discovery_failed")

            replace_pending_flow_id: str | None = None
            pending = self.oauth_flows.pending_reauth(source.id)
            if pending is not None:
                pending_flow_id, pending_binding = pending
                try:
                    pending_flow = await self._oauth_status(
                        pending_flow_id,
                        pending_binding.channel,
                    )
                    self._raise_if_flow_expired(pending_flow_id, pending_flow)
                except ModelHubError as error:
                    # Hub OAuth flow state is process-local. After a controller
                    # restart, its unknown-flow error reaches L2 as engine_down.
                    if (
                        error.code == "engine_down"
                        and pending_binding.channel == "hub"
                    ):
                        replace_pending_flow_id = pending_flow_id
                    elif error.code not in {"flow_expired", "flow_not_found"}:
                        raise
                else:
                    if pending_flow.state not in {"failed", "cancelled"}:
                        return {
                            "flow": _oauth_payload(
                                pending_flow,
                                channel=pending_binding.channel,
                                intent="reauth",
                            )
                        }
                    if self._is_hub_unsuccessful_terminal(
                        pending_binding,
                        pending_flow,
                    ):
                        config = (
                            await self._materialize_failed_hub_reauth(
                                pending_binding,
                                pending_flow,
                                config=config,
                            )
                            or config
                        )
                        source = self._source(config, source_id)
                    try:
                        self.oauth_flows.forget(pending_flow_id)
                    except OSError:
                        raise ModelHubError("engine_down", status=503) from None

            channel = cast(OAuthChannel, source.supply_channel)
            oauth_adapter = self._oauth_adapter(channel)
            recovered = source.state.status in {"needs_action", "error"} or bool(source.model_states)

            def mark_native_irreversible_start() -> Callable[[], None]:
                updated = self._clone_config(config)
                affected_backend = _NATIVE_VENDOR_BACKENDS[source.vendor]
                for candidate in updated.sources:
                    if (
                        candidate.supply_channel != "native_cli"
                        or _NATIVE_VENDOR_BACKENDS.get(candidate.vendor)
                        != affected_backend
                    ):
                        continue
                    # The state alone stops its models; their names are the user's choices and outlast the sign-in.
                    candidate.account_label = None
                    candidate.state = ModelHubSourceStateConfig(
                        status="needs_action",
                        detail_key="models.source.needs_action.oauth_expired",
                    )
                self._save_projection_neutral_blocking(config, updated)

                def restore_after_spawn_failure() -> None:
                    self._save_projection_neutral_blocking(updated, config)

                return restore_after_spawn_failure

            flow = await self._oauth_call(
                (
                    self.native_oauth_adapter.start_reauth(
                        source.id,
                        source.vendor,
                        on_irreversible_start=mark_native_irreversible_start,
                    )
                    if channel == "native_cli"
                    else oauth_adapter.start_oauth(source.id, source.vendor)
                )
            )
            if flow.source_id != source.id or flow.vendor != source.vendor:
                if channel == "hub":
                    await self._discard_unbound_hub_flow(flow)
                raise ModelHubError("flow_not_found", status=502)
            try:
                self.oauth_flows.remember(
                    flow.flow_id,
                    channel,
                    source.id,
                    source.vendor,
                    intent="reauth",
                    recovered=recovered,
                    replace_flow_id=replace_pending_flow_id,
                )
            except OSError:
                if channel == "hub":
                    await self._discard_unbound_hub_flow(flow)
                else:
                    try:
                        await self.native_oauth_adapter.cancel_oauth(flow.flow_id)
                    except Exception:
                        pass
                raise ModelHubError("engine_down", status=503) from None
            return {
                "flow": _oauth_payload(
                    flow,
                    channel=channel,
                    intent="reauth",
                )
            }

    async def oauth_start(self, payload: dict) -> dict:
        vendor = payload.get("vendor") if isinstance(payload, dict) else None
        channel = payload.get("channel") if isinstance(payload, dict) else None
        client_nonce = (
            payload.get("client_nonce") if isinstance(payload, dict) else None
        )
        if (
            not isinstance(payload, dict)
            or not isinstance(vendor, str)
            or channel not in {"native_cli", "hub"}
            or set(payload) - {"vendor", "channel", "client_nonce"}
            or (
                "client_nonce" in payload
                and not isinstance(client_nonce, str)
            )
        ):
            raise ModelHubError("flow_not_found", status=400)
        try:
            vendor = normalize_model_hub_vendor_id(vendor)
        except ValueError:
            raise ModelHubError("flow_not_found", status=400) from None
        oauth_channel = cast(OAuthChannel, channel)
        self._ensure_config_writable()
        nonce_key: tuple[str, str, OAuthChannel] | None = None
        if client_nonce is not None:
            try:
                nonce_claim = self.oauth_flows.claim_nonce(
                    client_nonce,
                    vendor,
                    oauth_channel,
                )
            except ValueError:
                raise ModelHubError("flow_not_found", status=400) from None
            nonce_key = (client_nonce, vendor, oauth_channel)
            if not nonce_claim.owner:
                if nonce_claim.status == "committed":
                    if nonce_claim.flow_id is None:
                        raise ModelHubError("flow_not_found", status=404)
                    return await self._replay_nonce_flow(nonce_claim.flow_id)
                task = self._oauth_start_tasks.get(nonce_key)
                if task is None:
                    raise ModelHubError("engine_down", status=503)
                return await asyncio.shield(task)

        # Everything the owner can wait on lives inside this coroutine, and that
        # is the invariant rather than an accident of layout: the claim above is
        # what a concurrent same-tuple retry looks for, and the ONLY release is
        # this coroutine's own ``finally``. So an owner await placed out here —
        # the native-slot read used to be one — strands the tuple until restart:
        # the retry finds a pending claim with no task and gets ``engine_down``,
        # and a cancelled owner never reaches the release at all.
        # ``test_nonce_oauth_start_retry_arriving_at_the_claim_joins_the_owner``
        # retries at the claim so the next pre-check cannot re-open the window.
        async def start_and_remember() -> dict:
            pending_source_id = _source_id()
            flow: OAuthFlowState | None = None
            flow_cleanup_done = False
            flow_cleanup_attempted = False
            try:
                if oauth_channel == "native_cli":
                    await self._settle_pending_native_creates(vendor)
                    async with self._mutation_lock:
                        # The sanctioned CLI keeps one credential per vendor, so
                        # a second native Source would describe a credential the
                        # first one already owns. The lock serializes this read
                        # with migration's native Source writer and with the
                        # re-check in ``_create_oauth_source``, so a flow that
                        # started before the first Source was persisted still
                        # cannot materialize a sibling.
                        occupied = self._existing_native_source(
                            self.store.load(),
                            vendor,
                        )
                    if occupied is not None:
                        raise ModelHubError(
                            "native_source_already_exists",
                            status=409,
                            detail="modelHub.errors.native_subscription_exists",
                            data={"existing_source_id": occupied.id},
                        )
                flow = await self._oauth_call(
                    self._oauth_adapter(oauth_channel).start_oauth(
                        pending_source_id,
                        vendor,
                    )
                )
                if flow.source_id != pending_source_id or flow.vendor != vendor:
                    flow_cleanup_attempted = True
                    flow_cleanup_done = await self._discard_started_oauth_flow(
                        flow,
                        oauth_channel,
                    )
                    if not flow_cleanup_done:
                        raise ModelHubError("engine_down", status=503)
                    raise ModelHubError("flow_not_found", status=502)
                if client_nonce is not None and flow.expires_at_iso is None:
                    flow_cleanup_attempted = True
                    flow_cleanup_done = await self._discard_started_oauth_flow(
                        flow,
                        oauth_channel,
                    )
                    if not flow_cleanup_done:
                        raise ModelHubError("engine_down", status=503)
                    raise ModelHubError("flow_not_found", status=502)
                self.oauth_flows.remember(
                    flow.flow_id,
                    oauth_channel,
                    pending_source_id,
                    vendor,
                    client_nonce=client_nonce,
                    expires_at_iso=(
                        flow.expires_at_iso if client_nonce is not None else None
                    ),
                )
            except BaseException as error:
                try:
                    if (
                        flow is not None
                        and not flow_cleanup_done
                        and not flow_cleanup_attempted
                    ):
                        flow_cleanup_attempted = True
                        await self._discard_started_oauth_flow(
                            flow,
                            oauth_channel,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if not isinstance(error, asyncio.CancelledError):
                        raise ModelHubError("engine_down", status=503) from None
                finally:
                    if client_nonce is not None:
                        try:
                            self.oauth_flows.release_nonce(
                                client_nonce,
                                vendor,
                                oauth_channel,
                            )
                        except (OSError, ValueError):
                            pass
                raise
            binding = self._oauth_binding(flow.flow_id)
            return {"flow": self._flow_payload(flow, binding)}

        if nonce_key is None:
            return await start_and_remember()
        task = asyncio.create_task(start_and_remember())
        self._oauth_start_tasks[nonce_key] = task

        def forget_settled_start(completed: asyncio.Task[dict]) -> None:
            if self._oauth_start_tasks.get(nonce_key) is completed:
                self._oauth_start_tasks.pop(nonce_key, None)

        task.add_done_callback(forget_settled_start)
        return await task

    def _oauth_result(
        self,
        flow_id: str,
        flow: OAuthFlowState,
    ) -> dict:
        binding = self._oauth_binding(flow_id)
        result = {"flow": self._flow_payload(flow, binding)}
        if flow.state != "success":
            return result
        source = self._completed_oauth_source(binding)
        if source is None:
            raise ModelHubError("flow_not_found", status=404)
        if binding.intent == "reauth":
            result.update(
                {
                    "source": self._source_payload(source),
                    "recovered": binding.recovered is True,
                    "interrupted_pairs": list(binding.interrupted_pairs),
                }
            )
        else:
            result.update(self._source_creation_result(source.to_payload()))
        return result

    async def oauth_status(self, flow_id: str) -> dict:
        binding = self._oauth_binding(flow_id)
        if binding.terminal_state == "cancelled":
            return self._oauth_result(
                flow_id,
                self._cancelled_oauth_flow(flow_id, binding),
            )
        completed = self._completed_oauth_flow(flow_id, binding)
        if completed is not None:
            return self._oauth_result(flow_id, completed)
        flow = await self._oauth_status(flow_id, binding.channel)
        self._raise_if_flow_expired(flow_id, flow)
        flow, repair_result = await self._materialize_completed_oauth(
            flow_id,
            binding,
            flow,
        )
        if repair_result is not None:
            return {
                "flow": self._flow_payload(flow, binding),
                **repair_result,
            }
        return self._oauth_result(flow_id, flow)

    async def oauth_submit(self, payload: dict) -> dict:
        flow_id = payload.get("flow_id") if isinstance(payload, dict) else None
        value = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(flow_id, str) or not isinstance(value, str):
            raise ModelHubError("flow_not_found", status=404)
        self._ensure_config_writable()
        binding = self._oauth_binding(flow_id)
        if binding.terminal_state == "cancelled":
            return self._oauth_result(
                flow_id,
                self._cancelled_oauth_flow(flow_id, binding),
            )
        completed = self._completed_oauth_flow(flow_id, binding)
        if completed is not None:
            return self._oauth_result(flow_id, completed)
        current = await self._oauth_status(flow_id, binding.channel)
        self._raise_if_flow_expired(flow_id, current)
        flow = await self._oauth_call(
            self._oauth_adapter(binding.channel).submit_oauth(flow_id, value),
            flow_id=flow_id,
        )
        flow, repair_result = await self._materialize_completed_oauth(
            flow_id,
            binding,
            flow,
        )
        if repair_result is not None:
            return {
                "flow": self._flow_payload(flow, binding),
                **repair_result,
            }
        return self._oauth_result(flow_id, flow)

    async def oauth_cancel(self, flow_id: object) -> None:
        if not isinstance(flow_id, str):
            raise ModelHubError("flow_not_found", status=404)
        terminal: tuple[OAuthFlowBinding, OAuthFlowState] | None = None
        async with self._mutation_lock:
            binding = self._oauth_binding(flow_id)
            if binding.terminal_state == "cancelled":
                return
            completed = self._completed_oauth_flow(flow_id, binding)
            if completed is not None:
                return
            flow = await self._oauth_status(flow_id, binding.channel)
            self._raise_if_flow_expired(flow_id, flow)
            if flow.state == "success" or self._is_hub_unsuccessful_terminal(
                binding,
                flow,
            ):
                terminal = (binding, flow)
            else:
                await self._oauth_call(
                    self._oauth_adapter(binding.channel).cancel_oauth(flow_id),
                    flow_id=flow_id,
                )
                if binding.channel == "hub":
                    cancelled = await self._oauth_status(
                        flow_id,
                        binding.channel,
                    )
                    if (
                        cancelled.state == "success"
                        or self._is_hub_unsuccessful_terminal(
                            binding,
                            cancelled,
                        )
                    ):
                        terminal = (binding, cancelled)
                    else:
                        self.oauth_flows.forget(flow_id)
                else:
                    if binding.client_nonce is not None:
                        self.oauth_flows.retain_cancelled(flow_id)
                    else:
                        self.oauth_flows.forget(flow_id)
        if terminal is not None:
            binding, flow = terminal
            await self._materialize_completed_oauth(
                flow_id,
                binding,
                flow,
            )
            if flow.state != "success":
                async with self._mutation_lock:
                    try:
                        if binding.client_nonce is not None:
                            self.oauth_flows.retain_cancelled(flow_id)
                        else:
                            self.oauth_flows.forget(flow_id)
                    except OSError:
                        raise ModelHubError("engine_down", status=503) from None

    async def _recover_resolution_sources(
        self,
        resolution: ModelHubTurnResolution,
    ) -> None:
        # Compatibility for existing callers: elapsed timers only admit a try.
        self.recovery.annotations(self.store.load())

    async def record_native_recovery(
        self,
        source_id: str,
        retry_state: ModelHubSourceStateConfig,
        generation: int,
        *,
        backend: EventAgent,
        model_id: str,
        target_model_id: str,
    ) -> None:
        """Clear only the cooldown retried by a successful native inference."""

        async with self._mutation_lock:
            config = self.store.load()
            source = next((item for item in config.sources if item.id == source_id), None)
            if (
                source is None or source.supply_channel != "native_cli"
                or retry_state.status != "cooldown" or source.state_for(target_model_id) != retry_state
                or not self._settlement_current(source, generation, target_model_id)
            ):
                return
            await self._publish_verified_route_inference(backend, model_id)
            updated = self._replace_source(
                config, source.with_model_state(target_model_id, None),
            )
            if not await self._save_runtime_config(config, updated):
                return
            self._record_event(
                agent=backend, kind="recover", model_id=model_id, reason="recovery",
                to_source=source_id, to_label=source.display_name, now=self.now(),
            )

    async def _publish_verified_route_inference(
        self, backend: str, model_id: str, observed_at: datetime | None = None,
    ) -> None:
        if self.on_verified_route_inference is not None:
            try:
                await self.on_verified_route_inference(backend, model_id, observed_at or self.now())
            except Exception:
                logger.exception("Could not record qualifying Model Hub recovery for held Harness inputs")

    def _log_skipped_route_verification(self, reason: str, backend: str, model_id: str, generation: int | None) -> None:
        # First output and terminal observations can repeat the same rejection.
        # Coalesce only logs, never the verification checks or their effects.
        if generation:
            key = (generation, reason)
            if key in self._recent_verification_skips:
                return
            self._recent_verification_skips.append(key)
        # Custom routes can contain private names. Never log the source, request or wire outcome.
        route = hashlib.sha256(json.dumps((backend, model_id), separators=(",", ":")).encode()).hexdigest()[:16]
        logger.info(
            "Model Hub route verification skipped: reason=%s route=%s generation=%s", reason, route, generation,
        )

    async def _probe_route_verification(self, backend: str, model_id: str) -> tuple[bool, datetime | None]:
        """Return whether to verify and the pre-probe time for the Harness observation fence."""
        callback = self.on_verified_route_inference
        if callback is None:
            return False, None
        from core.session_turns import SessionTurnManager

        # Only the Harness recorder has a known no-op condition. Wrappers,
        # mocks and other consumers must still receive every qualifying proof.
        if type(callback) is not MethodType or callback.__func__ is not SessionTurnManager.record_verified_outage_recovery:
            return True, None
        observed_at = self.now()
        try:
            waiting = await callback.__self__.has_waiting_outage_route(backend, model_id)
        except Exception:
            return True, observed_at  # The normal publication path owns failure handling.
        return waiting is not False or callback is not self.on_verified_route_inference, observed_at

    async def _record_recovery_success(
        self, source_id: str, generation: int | None, *, backend: EventAgent, model_id: str,
        tested_source: ModelHubSourceConfig | None = None, target_model_id: str | None = None,
    ) -> None:
        target = target_model_id or model_id
        observed_at = None
        self.balance.served(source_id)
        if tested_source is None:
            self._answered_at[source_id, target] = self.now()
        if tested_source is None and generation is not None:
            self._model_fences[source_id, target] = max(generation, self._model_fences.get((source_id, target), generation))
        if tested_source is None and generation is not None and not self.recovery.has_pending_state(source_id, target):
            # A probe may yield. Never let its latency qualify an observation
            # for a newer hold, and check live and persisted health after it.
            needs_verification, observed_at = await self._probe_route_verification(backend, model_id)
            if not needs_verification:
                # The production store serves a stat-validated, immutable snapshot.
                source = next((item for item in self.store.load().sources if item.id == source_id), None)
                if (
                    source is not None and source.supply_channel == "hub"
                    and source.state.status in {"active", "standby"} and target not in source.model_states
                    and not self.recovery.has_pending_state(source_id, target)
                ):
                    return
        async with self._mutation_lock:
            config = self.store.load()
            source = next((item for item in config.sources if item.id == source_id), None)
            if source is None or generation is None or source.supply_channel != "hub":
                if tested_source is None:
                    reason = "source_missing" if source is None else "generation_missing" if generation is None else "not_hub"
                    self._log_skipped_route_verification(reason, backend, model_id, generation)
                return
            if tested_source is not None:
                if (
                    source_identity(tested_source) != source_identity(source)
                    or tested_source.state != source.state
                    or generation != self._latest_manual_test.get(source_id)
                    or generation < self._latest_source_attempt_generation.get(source_id, generation)
                    or not any(model.id == model_id and not model.retired for model in source.models)
                ):
                    return
                blocked = source.state.status in {"needs_action", "error", "cooldown"}
                updated_source = replace(
                    source, manual_test_identity=identity_digest(source), verification_pending=None, model_states={},
                    subscription_times={"tested_at": self.now().isoformat()} if source.kind == "subscription" else {},
                    state=ModelHubSourceStateConfig(status="standby") if blocked else source.state,
                )
                if updated_source != source:
                    try:
                        if not await self._save_runtime_config(config, self._replace_source(config, updated_source)):
                            return
                    except (OSError, ModelHubError) as exc:
                        if isinstance(exc, ModelHubError) and exc.code not in {"config_recovery", "migration_item_conflict"}:
                            raise
                        logger.warning("Could not persist Model Hub manual Test result")
                        return
                self._fence_source_attempts(source, generation)
                recovered = self.recovery.clear_source(source_id) or blocked or bool(source.model_states)
            else:
                reason = self._settlement_rejection(source, generation, target)
                if reason is not None:
                    self._log_skipped_route_verification(reason, backend, model_id, generation)
                    return
                if source.state_for(target).status in {"needs_action", "error"}:
                    self._log_skipped_route_verification("source_blocked", backend, model_id, generation)
                    return
                await self._publish_verified_route_inference(backend, model_id, observed_at)
                recovered = self.recovery.succeeded(source, target)
                if recovered and target in source.model_states:
                    updated = self._replace_source(config, source.with_model_state(target, None))
                    try:
                        await self._save_runtime_config(config, updated)
                    except OSError:
                        logger.warning("Could not persist Model Hub recovered state")
            if recovered:
                self._record_event(
                    agent=backend, kind="recover", model_id=model_id,
                    reason="recovery", to_source=source.id, to_label=source.display_name, now=self.now(),
                )
        if recovered and self.on_source_recovered is not None:
            try:
                await self.on_source_recovered(source_id, target)
            except Exception:
                logger.exception("Could not free the chats that wait for a recovered Source")

    @staticmethod
    def _verified_recovery_outcome(outcome: RawCallOutcome) -> bool:
        # Buffered compatibility admission also sets stream_started on unknown
        # HTTP 200 bodies. Only the protocol evidence bit proves success here;
        # actual streaming output is read separately from the handle observer.
        return outcome.kind is RawOutcomeKind.SUCCESS and outcome.recovery_verified

    async def _write_cooldown_locked(
        self,
        config: ModelHubConfig,
        source: ModelHubSourceConfig,
        decision: ResolutionDecision,
        *,
        agent: EventAgent,
        model_id: str,
        detail_key: Optional[str] = None,
        emit_event: bool = True,
        target_model_id: str,
        retry_at: datetime | None = None,
    ) -> bool:
        retry_at = retry_at or self.now() + timedelta(seconds=decision.cooldown_seconds)
        saved = source.state_for(target_model_id)
        if (
            saved.status == "cooldown"
            and saved.retry_at is not None
            and not self.recovery.outlived_on_disk(source, target_model_id)
            and parse_model_hub_timestamp(saved.retry_at) >= retry_at
        ):
            return False
        already_cooling = saved.status == "cooldown"
        updated = self._replace_source(config, source.with_model_state(target_model_id, ModelHubSourceStateConfig(
            status="cooldown",
            retry_at=retry_at.isoformat(),
            detail_key=detail_key or f"models.source.cooldown.{decision.reason}",
        )))
        try:
            persisted = await self._save_runtime_config(config, updated)
        except OSError:
            # HTTP recovery already owns the live deadline. Failed telemetry
            # cannot replace the upstream result or erase temporary eligibility.
            logger.warning("Could not persist Model Hub cooldown state")
            persisted = False
        if persisted and not already_cooling and emit_event:
            self._record_event(
                agent=agent,
                kind="cooldown",
                model_id=model_id,
                reason=cast(EventReason, decision.reason),
                from_source=source.id,
                from_label=source.display_name,
                now=self.now(),
            )
        return persisted

    async def _settle_fallback_source(
        self,
        source: ModelHubSourceConfig,
        decision: ResolutionDecision,
        *,
        backend: BackendName,
        model_id: str,
        emit_event: bool = True,
        detail_key: Optional[str] = None,
        settlement_generation: Optional[int] = None,
        outcome: RawCallOutcome | None = None,
        recovery_request: RecoveryRequest | None = None,
        target_model_id: str | None = None,
        alone: bool = False,
    ) -> tuple[EventReason, bool]:
        """Settle the exact target. Keep menu identity for the route event only."""

        target = target_model_id or model_id
        if decision.reason is None:
            raise AssertionError("fallback-class outcome must retain its Source reason")
        event_reason = cast(EventReason, decision.reason)
        quota = quota_notice(source.display_name, decision, outcome)
        if recovery_request is not None and decision.reason != "model_unavailable":
            recovery_request.quota = quota
        if alone or decision.reason in {"request_refused", "model_unavailable"}:
            # No health verdict or retry timer. Give a half-open slot back.
            self.recovery.release(source.id, target, settlement_generation)
            if decision.reason == "model_unavailable" and outcome is not None and not outcome.local_model_unregistered:
                # The provider said it. The engine's own gap closes as soon as it has registered its models.
                self._unoffered_until[source.id, target] = self.recovery.monotonic() + _UNOFFERED_SECONDS
            return event_reason, False
        settlement_rule = source_settlement_rule(event_reason)
        if outcome is not None and outcome.stream_started and (
            decision.reason == "network" or not decision.write_health
        ):
            # The Source had just answered. A rest, however short, would also hold every other chat on
            # it until the next request shows output.
            return event_reason, False
        if (
            decision.reason == "unclassified_error"
            and outcome is not None
            and outcome.http_status is not None
            and 200 <= outcome.http_status < 300
        ):
            # An error frame no machine code names, inside a response the upstream
            # accepted, is ambiguous evidence: the relay, the engine, or a transient
            # fault. It ends this attempt and never writes Source health, but a
            # half-open attempt still gives its slot back.
            self.recovery.release(source.id, target, settlement_generation)
            return event_reason, False
        # Generations are minted at attempt start and nowhere else. A settlement
        # that carries none cannot prove it is not superseded, so it does not
        # write Source health; minting one here would let any stale attempt
        # certify itself as the newest. History, the terminal outcome, and the
        # projection are produced by the caller and stay unaffected.
        if settlement_generation is None:
            return event_reason, False
        generation = settlement_generation
        async with self._mutation_lock:
            self.recovery.release(source.id, target, generation)
            config = self.store.load()
            try:
                current = self._source(config, source.id)
            except ModelHubError:
                return event_reason, False
            if not self._settlement_current(current, generation, target) and not (
                settlement_rule.status == "cooldown" and self._refusal_counts(current, generation, target)
            ):
                return event_reason, False
            if current.state.status in {"needs_action", "error"} or not source_settlement_allowed(
                current.state_for(target).status, event_reason,
            ):
                return event_reason, False
            if settlement_rule.status == "cooldown":
                retry_at = None
                changed = True
                if current.supply_channel == "hub":
                    retry_at, changed = self.recovery.failed(
                        current, event_reason, model_id=target,
                        generation=generation, quota=quota,
                        retry_after=outcome.retry_after if outcome is not None else None,
                        retry_after_ms=getattr(outcome, "retry_after_ms", None) if outcome is not None else None,
                        response_received_at=outcome.response_received_at if outcome is not None else None,
                        upstream_retry_at=decision.retry_at,
                        quota_reset_advice=outcome.quota_reset_advice if outcome and event_reason == "quota_exhausted" else None,
                        retry_delays=decision.retry_delays,
                        provider_reset=quota_reset_evidence(decision, outcome),
                    )
                    if recovery_request is not None and quota is not None and event_reason == "quota_exhausted":
                        # With the time at which it is asked again, which may be later than the one it named.
                        recovery_request.quota = self.recovery.waiting_quota(current, target) or quota
                if not changed:
                    return event_reason, False
                if not settlement_rule.may_write_health or not decision.write_health:
                    if emit_event:
                        self._record_event(
                            agent=cast(EventAgent, backend), kind="cooldown", model_id=model_id,
                            reason=event_reason, from_source=current.id,
                            from_label=current.display_name, now=self.now(),
                        )
                    return event_reason, False
                persisted = await self._write_cooldown_locked(
                    config,
                    current,
                    decision,
                    agent=cast(EventAgent, backend),
                    model_id=model_id,
                    target_model_id=target,
                    detail_key=detail_key,
                    emit_event=emit_event,
                    retry_at=retry_at,
                )
            else:
                blocker_detail_key = detail_key or {
                    "credential_expired": "models.source.needs_action.oauth_expired",
                    "credential_revoked": "models.source.needs_action.credential_revoked",
                    "balance_exhausted": "models.source.needs_action.balance_exhausted",
                    "account_banned": "models.source.needs_action.account_banned",
                    "plan_excludes_product": "models.source.needs_action.plan_excludes_product",
                    "spend_limit_reached": "models.source.needs_action.spend_limit_reached",
                    "unclassified_error": "models.source.error.unclassified",
                }[event_reason]
                persisted = await self._write_source_blocker_locked(
                    config,
                    current,
                    backend=backend,
                    model_id=model_id,
                    target_model_id=target,
                    detail_key=blocker_detail_key,
                    reason=event_reason,
                    emit_event=emit_event,
                )
            self.recovery.release(source.id, target, generation)
        return event_reason, persisted

    def _has_ready_backup(self, resolved: ResolvedInvocation) -> bool:
        """Whether the next request like this one could run through the Hub on another Source right now."""

        _config, resolution = self._inspect_terminal_chain(
            backend=resolved.backend, model_id=resolved.requested_model_id, reasoning_effort=resolved.routing_effort,
            unavailable_source_ids=frozenset(),  # Only Hub hops count here.
        )
        return any(
            hop.runnable and hop.source is not None and hop.source.supply_channel == "hub"
            and hop.source_id != resolved.source_id
            for hop in resolution.inspected_hops
        )

    def _inspect_terminal_chain(
        self,
        *,
        backend: BackendName,
        model_id: str,
        config: ModelHubConfig | None = None,
        unavailable_source_ids: frozenset[str] | None = None,
        refused_source_ids: frozenset[str] = frozenset(),
        unsupported_hops: frozenset[tuple[str, str]] = frozenset(),
        reasoning_effort: str | None = None,
        request: object = None,
    ) -> tuple[ModelHubConfig, ModelHubTurnResolution]:
        """Inspect the complete effective chain used by the next turn.

        ``config`` is a view of the stored config, for a backend that can take
        only part of what is stored; by default the stored config is inspected.
        """

        config = config if config is not None else self.store.load()
        resolution = resolve_model_hub_turn(
            config,
            backend,
            model_id,
            now=self.now(),
            unavailable_source_ids=(
                unavailable_source_ids if unavailable_source_ids is not None
                else self._unavailable_native_sources(config, backend)
            ),
            reasoning_effort=reasoning_effort,
            excluded_runnable_sources=refused_source_ids,
            excluded_runnable_hops=unsupported_hops,
            live_recovery={**self.recovery_annotations(config), **getattr(request, "own_rests", {})},
        )
        return config, resolution

    def _produce_attempt_terminal_outcome(
        self,
        *,
        backend: BackendName,
        model_id: str,
        source_id: str,
        source_model_id: str,
        outcome: RawCallOutcome,
        decision: ResolutionDecision,
        unavailable_source_ids: frozenset[str],
        source_transition_persisted: bool | None = None,
        inventory_member: bool = True,
        reasoning_effort: str | None = None,
    ) -> TurnOutcomeProjectionInput | None:
        """Produce the sole complete terminal projection after attempt settlement."""

        if (
            outcome.stream_started
            and decision.reason is None
            and decision.error_code == "stream_interrupted"
        ):
            # A refresh-capable credential remains usable for a later turn,
            # while replay after output is still forbidden for this turn.
            return None
        if decision.reason == "request_refused" and outcome.stream_started:
            return self._produce_refused_terminal_outcome(
                (self._source_label(self.store.load(), source_id),), stream_started=True,
            )
        category = terminal_outcome_category(outcome, decision)
        if category == "served":
            return produce_turn_outcome("turn.served")
        if category == "request_nonfallback":
            config, resolution = self._inspect_terminal_chain(
                backend=backend, model_id=model_id, reasoning_effort=reasoning_effort,
                unavailable_source_ids=unavailable_source_ids,
            )
            return produce_turn_outcome(
                "turn.request_nonfallback",
                config=config,
                resolution=resolution,
                upstream_detail=outcome.upstream_detail,
                # Identifies the refusing hop only; this row appends no suffix.
                last_upstream_failure=self._upstream_failure(
                    self._source_label(config, source_id), outcome, source_id=source_id,
                    model_id=source_model_id, inventory_member=inventory_member,
                ),
            )
        if category == "upstream_protocol":
            # The Gateway's existing protocol-error copy is the positive row;
            # a request-incompatible projection would misclassify the failure.
            return None
        if category == "engine_down":
            return replace(
                produce_turn_outcome("turn.engine_down", stream_started=outcome.stream_started),
                local_error_detail=format_os_errno(outcome.os_errno),
            )
        if (
            category == "fallback_source"
            and outcome.stream_started
            and decision.reason == "network"
            and not source_settlement_rule(decision.reason).may_write_health
        ):
            # G-34 owns the future projection for a truncated stream whose
            # transport failure leaves the same hop current.
            return None
        if category != "fallback_source":
            raise AssertionError("attempt terminal producer received a non-failure")

        config, resolution = self._inspect_terminal_chain(
            unavailable_source_ids=unavailable_source_ids,
            backend=backend,
            model_id=model_id,
            reasoning_effort=reasoning_effort,
        )
        source_label = self._source_label(config, source_id)
        quota_cut = quota_cut_or_none(
            lambda: self._attempt_quota_cut(
                model_id=model_id, source_id=source_id, source_model_id=source_model_id,
                source_label=source_label, decision=decision, outcome=outcome, resolution=resolution,
            ),
            context=f"backend={backend} source={source_id}",
        )
        return replace(
            produce_turn_outcome(
                "turn.streamed_fallback",
                config=config,
                resolution=resolution,
                attempted_hop=(source_id, source_model_id),
                source_transition_persisted=source_transition_persisted,
                last_upstream_failure=self._upstream_failure(
                    source_label, outcome, source_id=source_id,
                    model_id=source_model_id, inventory_member=inventory_member,
                ),
            ),
            quota_cut=quota_cut,
        )

    def _attempt_quota_cut(
        self,
        *,
        model_id: str,
        source_id: str,
        source_model_id: str,
        source_label: str,
        decision: ResolutionDecision,
        outcome: RawCallOutcome,
        resolution: ModelHubTurnResolution,
        generation: int | None = None,
    ) -> QuotaCutEvidence | None:
        """A surfaced attempt's quota cut, unless its route owes the user an action once the cut hop cools.

        Judged on the prospective route, so it gives the same answer before and
        after settlement: another hop that can still run keeps it a cut;
        otherwise the exhausted hop counts as cooling (unless it already needs
        action) and every other hop must be waiting too. A declined Source
        transition that leaves the projection without supply facts changes
        nothing here.
        """

        if decision.reason != "quota_exhausted":
            return None
        cut = [hop for hop in resolution.inspected_hops if (hop.source_id, hop.model_id) == (source_id, source_model_id)]
        others = [hop for hop in resolution.inspected_hops if (hop.source_id, hop.model_id) != (source_id, source_model_id)]
        waits = all(hop.runnable or hop.temporary_blocker for hop in cut) and all(hop.temporary_blocker for hop in others)
        if not waits and not any(hop.runnable for hop in others):
            return None
        return attempt_quota_cut(
            decision, outcome, requested_model=model_id, source_id=source_id, source_label=source_label,
            reset_at=self.recovery.quota_until(source_id, source_model_id, decision, outcome, generation=generation),
        )

    @staticmethod
    def _source_label(config: ModelHubConfig, source_id: str) -> str:
        return next(
            (source.display_name for source in config.sources if source.id == source_id), source_id,
        )

    @staticmethod
    def _upstream_failure(
        source_label: str, outcome: RawCallOutcome, *, source_id: str = "",
        model_id: str = "", inventory_member: bool = True,
    ) -> TurnUpstreamFailure | None:
        if not outcome.upstream_detail and outcome.kind is not RawOutcomeKind.HTTP_ERROR:
            return None
        if outcome.kind in {RawOutcomeKind.NETWORK_ERROR, RawOutcomeKind.TIMEOUT}:
            # The engine's own connection diagnostic: no upstream answered.
            return TurnUpstreamFailure(
                source=source_label,
                http_status=None,
                detail=outcome.upstream_detail,
                connection_error=True,
                source_id=source_id,
                model_id=model_id,
                inventory_member=inventory_member,
            )
        status = outcome.http_status
        return TurnUpstreamFailure(
            source=source_label,
            http_status=(
                status
                if type(status) is int and 300 <= status <= 599
                else None
            ),
            detail=outcome.upstream_detail or "",
            source_id=source_id,
            model_id=model_id,
            inventory_member=inventory_member,
        )

    def _produce_no_candidate_terminal_outcome(
        self,
        *,
        config: ModelHubConfig,
        resolution: ModelHubTurnResolution,
        last_upstream_failure: TurnUpstreamFailure | None = None,
        # Shares the exhausted producer's signature; a request that attempted
        # nothing carries no attempt evidence.
        quota_cut: QuotaCutEvidence | None = None,
    ) -> TurnOutcomeProjectionInput:
        # Nothing was attempted, so only the route's own blocked state can name a cut.
        return replace(
            produce_turn_outcome(
                no_candidate_decision(config, resolution),
                config=config,
                resolution=resolution,
                last_upstream_failure=last_upstream_failure,
            ),
            quota_cut=quota_cut_or_none(
                lambda: blocked_quota_cut(resolution, self.recovery),
                context=f"backend={resolution.backend} model={resolution.requested_model}",
            ),
        )

    @staticmethod
    def _produce_model_unavailable_outcome(failure: TurnUpstreamFailure) -> TurnOutcomeProjectionInput:
        return produce_turn_outcome(
            "turn.model_unavailable", unavailable_model=failure.model_id, last_upstream_failure=failure,
        )

    @staticmethod
    def _produce_refused_terminal_outcome(
        source_labels: tuple[str, ...], *, stream_started: bool = False,
        last_upstream_failure: TurnUpstreamFailure | None = None,
    ) -> TurnOutcomeProjectionInput:
        """A request verdict from its attempted Sources, independent of next-turn supply."""
        return produce_turn_outcome(
            "turn.streamed_refusal" if stream_started else "turn.refused",
            refused_sources=source_labels, last_upstream_failure=last_upstream_failure,
        )

    @staticmethod
    def _produce_exhausted_terminal_outcome(
        *,
        config: ModelHubConfig,
        resolution: ModelHubTurnResolution,
        last_upstream_failure: TurnUpstreamFailure | None = None,
        quota_cut: QuotaCutEvidence | None = None,
    ) -> TurnOutcomeProjectionInput:
        # The newest failed attempt decides: an earlier hop's quota never explains a later failure.
        return replace(
            produce_turn_outcome(
                "turn.exhausted",
                config=config,
                resolution=resolution,
                last_upstream_failure=last_upstream_failure,
            ),
            quota_cut=quota_cut,
        )

    @staticmethod
    def _mark_source_unverified(source: ModelHubSourceConfig) -> None:
        # Persist identity with the credential, including same-handle reauth: the marker clears once a call verifies
        # the credential, and the generation keeps it, so the Source's identity never reverts to an earlier one.
        marker = f"vp_{uuid.uuid4().hex}"
        source.verification_pending = marker
        source.credential_generation = marker
        source.manual_test_identity = None
        source.subscription_times = {}
        source.model_states = {}

    async def _verify_successful_source(
        self,
        source_id: str,
        credential_ref: str | None,
        verification_pending: str | None,
        outcome: RawCallOutcome,
    ) -> None:
        """Retire pending verification only for the current credential's call.

        The Source's identity does not include the marker, so retiring it changes no identity: health, retry state
        and evidence all carry over.
        """
        if outcome.kind is not RawOutcomeKind.SUCCESS or verification_pending is None:
            return

        def clear_current(config: ModelHubConfig) -> bool:
            current = next((item for item in config.sources if item.id == source_id), None)
            if (
                current is None
                or current.credential_ref != credential_ref
                or current.verification_pending != verification_pending
            ):
                return False
            current.verification_pending = None
            return True

        try:
            async with self._mutation_lock:
                # Held under the mutation lock until the write lands, even if the caller is cancelled.
                await run_owned_in_thread(self.store.mutate, clear_current)
            return
        except ValueError as exc:
            if "recovery warnings" not in str(exc):
                raise
            logger.warning("Could not persist Model Hub verification state during config recovery")
        except OSError:
            # Advisory bookkeeping must not turn a completed model call into a
            # failed response. Retain pending verification for the next success.
            logger.warning("Could not persist Model Hub verification state")

    async def settle_handle_outcome(
        self,
        resolved: ResolvedInvocation | None,
        outcome: RawCallOutcome | None,
        *,
        termination_origin: HandleTerminationOrigin,
        record_attempt: Callable[[RawCallOutcome, ResolutionDecision], None],
        allow_buffered_replay: bool = False,
        record_quota_cut: Callable[[QuotaCutEvidence], None] | None = None,
    ) -> HandleSettlement:
        """Settle every consumed hub handle before its terminal facts are exposed."""

        try:
            return await self._settle_handle_outcome(
                resolved, outcome, termination_origin=termination_origin, record_attempt=record_attempt,
                allow_buffered_replay=allow_buffered_replay, record_quota_cut=record_quota_cut,
            )
        finally:
            if resolved is not None:
                self.recovery.release(resolved.source_id, resolved.model_id, resolved.settlement_generation)

    async def _settle_handle_outcome(
        self,
        resolved: ResolvedInvocation | None,
        outcome: RawCallOutcome | None,
        *,
        termination_origin: HandleTerminationOrigin,
        record_attempt: Callable[[RawCallOutcome, ResolutionDecision], None],
        allow_buffered_replay: bool,
        record_quota_cut: Callable[[QuotaCutEvidence], None] | None = None,
    ) -> HandleSettlement:
        observed_output = False
        if resolved is not None and resolved.handle is not None and not allow_buffered_replay:
            observed_output = await self._observe_handle_recovery(
                resolved.source_id, resolved.settlement_generation, resolved.handle,
                backend=resolved.backend, model_id=resolved.requested_model_id, target_model_id=resolved.model_id,
            )
        if termination_origin in {"downstream_cancel", "local_delivery_failure"} and outcome is None:
            # Closing a still-live producer does not manufacture its terminal.
            # Metering already retained every observed token; release admission
            # without classifying a local disk failure as an upstream refusal.
            return HandleSettlement(
                outcome=None,
                decision=None,
                turn_outcome=produce_turn_outcome(
                    "turn.canceled" if termination_origin == "downstream_cancel" else "turn.engine_down",
                ),
            )
        if termination_origin in {"downstream_cancel", "local_delivery_failure"}:
            # A producer result committed during close still owns its Source
            # settlement; a local delivery failure projects separately afterwards.
            termination_origin = "upstream_terminal"
        if termination_origin != "upstream_terminal":
            raise AssertionError("unknown handle termination origin")
        if resolved is None or resolved.supply_channel != "hub":
            raise AssertionError("post-handle settlement requires a hub stream")
        if outcome is None:
            raise AssertionError("upstream handle termination requires an outcome")
        decision = await self._classify_credential_outcome(
            resolved.credential_ref,
            outcome,
            inventory_member=resolved.inventory_member,
        )
        # Only the gateway can grant replay of a fully buffered, uncommitted
        # Responses body. Keep the upstream stream_started fact for accounting.
        retry_overload = (
            allow_buffered_replay
            and outcome.kind is RawOutcomeKind.HTTP_ERROR and outcome.http_status == 200
            and outcome.stream_started
            and decision.action == "surface" and decision.reason == "server_error"
        )
        transport_failure = outcome.responses_transport_failure
        if transport_failure:
            # Even a bodyless prelude retained as a stream cannot fall through:
            # unless the buffer owner explicitly grants replay it is terminal.
            decision = ResolutionDecision("surface", reason="unclassified_error", error_code="stream_interrupted")
        if retry_overload or (transport_failure and allow_buffered_replay):
            decision = replace(decision, action="fallback", error_code=None)
        elif allow_buffered_replay and resolved.handle is not None:
            # Preserve ordinary first-output recovery evidence, but not for the
            # discarded overload: it must extend the existing failure streak,
            # not briefly announce recovery and reset its own backoff.
            observed_output = await self._observe_handle_recovery(
                resolved.source_id, resolved.settlement_generation, resolved.handle,
                backend=resolved.backend, model_id=resolved.requested_model_id, target_model_id=resolved.model_id,
            )
        # Read once, before publishing the attempt and its cut together. Never
        # wait for a CLI after committing the Source transition below.
        unavailable = frozenset()
        if decision.action == "surface" and (decision.reason is not None or outcome.kind is RawOutcomeKind.HTTP_ERROR):
            unavailable = await self._read_unavailable_native_sources(self.store.load(), resolved.backend)
        record_attempt(outcome, decision)
        if record_quota_cut is not None and decision.action == "surface" and decision.reason == "quota_exhausted":
            # The caller may already hold the forwarded quota frame and report the
            # failure while settlement below is still running. Record the cut now,
            # in the same step as its attempt, so that report cannot outrun it.
            def record_early_quota_cut() -> None:
                _, resolution = self._inspect_terminal_chain(
                    backend=resolved.backend, model_id=resolved.requested_model_id,
                    reasoning_effort=resolved.routing_effort, unavailable_source_ids=unavailable,
                )
                quota_cut = self._attempt_quota_cut(
                    resolution=resolution, model_id=resolved.requested_model_id,
                    source_id=resolved.source_id, source_model_id=resolved.model_id,
                    source_label=resolved.source_label,
                    decision=decision, outcome=outcome, generation=resolved.settlement_generation,
                )
                if quota_cut is not None:
                    record_quota_cut(quota_cut)

            quota_cut_or_none(
                record_early_quota_cut, context=f"backend={resolved.backend} source={resolved.source_id}",
            )
        if decision.action == "return":
            if self._verified_recovery_outcome(outcome):
                await self._record_recovery_success(
                    resolved.source_id, resolved.settlement_generation,
                    backend=resolved.backend, model_id=resolved.requested_model_id, target_model_id=resolved.model_id,
                )
            elif not observed_output and outcome.kind is RawOutcomeKind.SUCCESS:
                self._log_skipped_route_verification(
                    "no_protocol_evidence", resolved.backend, resolved.requested_model_id, resolved.settlement_generation,
                )
            await self._verify_successful_source(
                resolved.source_id, resolved.credential_ref, resolved.verification_pending, outcome,
            )
            await self._record_native_successes(resolved, outcome)
            return HandleSettlement(
                outcome=outcome,
                decision=decision,
                turn_outcome=self._produce_attempt_terminal_outcome(
                    unavailable_source_ids=unavailable,
                    backend=resolved.backend,
                    model_id=resolved.requested_model_id,
                    source_id=resolved.source_id,
                    source_model_id=resolved.model_id,
                    reasoning_effort=resolved.routing_effort,
                    outcome=outcome,
                    decision=decision,
                ),
            )
        if decision.action != "surface" and not (retry_overload or transport_failure):
            raise AssertionError("consumed streams cannot retry or fall through")
        source_transition_persisted: bool | None = None
        if decision.reason is not None:
            source_transition_persisted = False
        if decision.reason is not None and not resolved.thread_attempt and not transport_failure:
            config = self.store.load()
            source = next(
                (item for item in config.sources if item.id == resolved.source_id),
                None,
            )
            if source is not None:
                rest = decision
                if outcome.dropped_stream and self._has_ready_backup(resolved):
                    # Left without a rest, a Source that cuts every answer would never give way to it.
                    rest = replace(
                        decision, cooldown_seconds=RETRY_DELAYS["server_error"][0], retry_delays=None, write_health=True,
                    )
                _reason, source_transition_persisted = await self._settle_fallback_source(
                    source,
                    rest,
                    backend=resolved.backend,
                    model_id=resolved.requested_model_id, target_model_id=resolved.model_id,
                    settlement_generation=resolved.settlement_generation,
                    outcome=outcome,
                )
        if decision.action == "fallback":
            # Both grants discard only the gateway's uncommitted body. Only
            # overload participates in shared Source settlement/backoff above.
            return HandleSettlement(outcome=outcome, decision=decision, turn_outcome=None)
        return HandleSettlement(
            outcome=outcome,
            decision=decision,
            turn_outcome=self._produce_attempt_terminal_outcome(
                unavailable_source_ids=unavailable,
                backend=resolved.backend,
                model_id=resolved.requested_model_id,
                source_id=resolved.source_id,
                source_model_id=resolved.model_id,
                reasoning_effort=resolved.routing_effort,
                outcome=outcome,
                decision=decision,
                source_transition_persisted=source_transition_persisted,
                inventory_member=resolved.inventory_member,
            ),
        )

    async def _record_native_successes(self, resolved: ResolvedInvocation, outcome: RawCallOutcome) -> None:
        """Positive evidence for each natively declared tool the served response proves ran (§3.2).

        Display-only history, written after the response completed. It is
        keyed on the identity the hop was resolved under: a Source changed
        since is not vouched for.
        """

        proven = resolved.hosted_calls & outcome.hosted_tools
        if not proven or resolved.origin is None:
            return
        # The config grows with use: read it off the controller loop.
        config = await asyncio.to_thread(self.store.load)
        source = next((item for item in config.sources if item.id == resolved.source_id), None)
        if source is None or identity_digest(source) != resolved.origin.identity:
            return
        for tool in sorted(proven):
            await self.record_hosted_success(source, resolved.model_id, tool, "native", engine_release=outcome.engine_release)

    def _emit_switch(
        self,
        *,
        agent: EventAgent,
        model_id: str,
        failed_source: Optional[ModelHubSourceConfig],
        failed_reason: Optional[EventReason],
        source: ModelHubSourceConfig,
    ) -> None:
        if failed_source is None or failed_reason is None:
            return
        billing_note = (
            "entered_metered" if failed_source.billing == "monthly" and source.billing == "metered" else None
        )
        self._record_event(
            agent=agent,
            kind="switch",
            model_id=model_id,
            reason=failed_reason,
            from_source=failed_source.id,
            to_source=source.id,
            from_label=failed_source.display_name,
            to_label=source.display_name,
            billing_note=billing_note,
            now=self.now(),
        )

    def declared_route_efforts(self, config: ModelHubConfig, backend: BackendName, model_id: str) -> list[str] | None:
        """Read the exact route's declared ladder; no capability is inferred from a menu ID."""
        route = self._invocation_resolution(config, backend, model_id)
        return route_metadata(route).get("family_efforts")

    def _invocation_resolution(
        self,
        config: ModelHubConfig,
        backend: BackendName,
        model_id: str,
        supply_channel: Literal["hub"] | None = None,
        *,
        request: Mapping[str, Any] | None = None,
        unavailable_source_ids: frozenset[str] | None = None,
        asking: PersonQuestion | None = None,
    ) -> ModelHubTurnResolution:
        if config.agents[backend].mode != "hub":
            # Only Hub turns reach the gateway. One admitted before a switch to
            # Direct keeps resolving its routes until it ends; new turns launch
            # Direct, so they never get here.
            config = self._clone_config(config)
            config.agents[backend].mode = "hub"
        live_recovery = {**self.recovery_annotations(config), **getattr(request, "own_rests", {})}
        if asking is not None and self.recovery.may_ask(asking):
            # For this request alone the rest is over.
            hop_key = asking.source_id, asking.model_id
            live_recovery[hop_key] = replace(live_recovery[hop_key], retry_at=None)
        resolution = resolve_model_hub_turn(
            config,
            backend,
            model_id,
            now=self.now(),
            unavailable_source_ids=(
                unavailable_source_ids if unavailable_source_ids is not None
                else self._unavailable_native_sources(config, backend)
            ),
            supply_channel=supply_channel,
            reasoning_effort=_routing_effort(request),
            live_recovery=live_recovery,
        )
        if resolution.channel == "direct":
            raise ModelHubError("mapping_target_unavailable", status=409)
        # Apply the same stable ordering at selection and at locked admission, never to the saved chain.
        # Last comes a Source that lately did not serve this model, before it the one that stayed silent.
        last, now = getattr(getattr(request, "vibey_stream", None), "last_source", None), self.recovery.monotonic()
        if last or self._unoffered_until:
            ordered = sorted(resolution.candidate_hops, key=lambda hop: (
                self._unoffered_until.get((hop.source_id, hop.model_id), now) > now, hop.source_id == last,
            ))
            resolution = replace(resolution, candidate_hops=tuple(ordered))
        return resolution

    async def _invoke_admitted(
        self,
        *,
        source: ModelHubSourceConfig,
        model_id: str,
        requested_model_id: str,
        request: Mapping[str, Any],
        stream: bool,
        backend: BackendName,
        excluded_source_ids: set[str],
        excluded_hops: set[tuple[str, str]] | None = None,
        supply_channel: Literal["hub"] | None = None,
        exact_retry: bool = False,
        on_admitted: Callable[[int, bool], None] | None = None,
        recovery_request: RecoveryRequest | None = None,
        hosted: HostedContent = HostedContent(),
        fast_catalog: FastModeCatalog | None = None,
    ) -> InvokeHandle:
        while True:
            await self._mutation_lock.acquire()
            held = True
            generation: int | None = None
            admission_confirmed = False

            def release_exclusion() -> None:
                nonlocal held
                if held:
                    held = False
                    self._mutation_lock.release()

            def admitted() -> None:
                nonlocal admission_confirmed
                admission_confirmed = True
                release_exclusion()
                if on_admitted is not None:
                    on_admitted(generation, candidate.inventory_member)

            try:
                config = self.store.load()
                unavailable = await self._read_unavailable_native_sources(config, backend, required=supply_channel is None)
                asking = recovery_request.asking if recovery_request is not None else None
                resolution = self._invocation_resolution(
                    config, backend, requested_model_id, supply_channel, request=request, asking=asking,
                    unavailable_source_ids=unavailable,
                )
                pinned_hop = _pinned_hop(request, backend)
                candidates = [
                    hop for hop in resolution.candidate_hops
                    if not hop.excluded_by(excluded_source_ids, excluded_hops or ())
                    and (pinned_hop is None or (hop.source_id, hop.model_id) == pinned_hop)
                ]
                candidate = next(
                    (
                        hop for hop in candidates
                        if not exact_retry or (hop.source_id, hop.model_id) == (source.id, model_id)
                    ),
                    None,
                )
                if (
                    candidate is None
                    or candidate.source != source
                    or candidate.model_id != model_id
                ):
                    raise _InvocationPlanChanged
                attempt_request = request
                short_first_byte = (
                    backend == "vibey"
                    and stream
                    and not exact_retry
                    and isinstance(request, ModelHubRequest)
                    and source.kind == "subscription"
                    and source.vendor == "gemini"
                    and source.protocol == "google"
                )
                if short_first_byte:
                    position = candidates.index(candidate)
                    short_first_byte = any(
                        hop.source is not None
                        and hop.source_id != source.id
                        and hop.model_id == model_id
                        and not self._effort_refused(hop.source, hop.model_id, request)
                        and _google_admission_skip_reason(
                            getattr(request, "protocol", None),
                            hop.source.protocol,
                            hop.model_id,
                            stream,
                            engine=self.hosted_evidence().engine,
                        ) is None
                        for hop in candidates[position + 1:]
                    )
                identity = identity_digest(source)
                if backend == "vibey":
                    reason = _google_admission_skip_reason(
                        getattr(request, "protocol", None), source.protocol, model_id, stream,
                        engine=self.hosted_evidence().engine,
                    )
                    if reason is not None:
                        raise _InvocationUnsupported(reason)
                    # Validate the exact rechecked admission snapshot for every
                    # hop, including fallback/refresh. Persisted ids stay intact;
                    # refusal must precede a transport, attempt, or recovery slot.
                    try:
                        origin = HopOrigin(source.vendor, source.protocol, model_id, source.id, identity)
                        origin.response_headers()
                    except ServedHopHeaderTooLarge:
                        raise ModelHubError("served_hop_too_large", status=422) from None
                    # Opaque payloads are bound to the account that issued them,
                    # the Source identity, not only to the origin (C-6 item 6). The
                    # request was rendered for the launch primary's identity; the
                    # serving one is read on this final snapshot, so a key rotated
                    # while the engine was prepared counts.
                    primary = getattr(request, "primary_origin", None)
                    other_account = (
                        primary != origin or primary.source != origin.source or primary.identity != identity
                    )
                    if pinned_hop is None and other_account:
                        # An unpinned request is stripped for any other account.
                        attempt_request = without_opaque_history(request)
                    elif (
                        other_account
                        and primary is not None
                        and pinned_hop == (primary.source, primary.model)
                    ):
                        # A pinned request is never rewritten: rendered for the
                        # primary's identity, it cannot go to the primary under
                        # another, so Vibey renders it again portably.
                        raise _pin_unavailable()
                    # Only the admitted attempt knows which vendor will read this Chat history.
                    if (
                        source.kind == "api_key" and source.protocol == "openai_chat"
                        and getattr(request, "protocol", None) == "openai_chat"
                        and (entry := api_key_vendor_entry(source.vendor)) and entry.chat_tool_reasoning_required
                        and (source.base_url is None or is_official_api_key_endpoint(source.vendor, source.base_url))
                    ):
                        history = tool_reasoning_history(attempt_request, other_account=other_account)
                        if history is not None:
                            attempt_request = _with_body_fields(attempt_request, {"messages": history})
                    # Hosted content is admitted on this final snapshot, so evidence
                    # or a Source that changed while the engine was prepared counts.
                    if hosted and not self._admits_hosted(hosted, source, model_id):
                        raise _pin_unavailable()
                    # Native content stays on one identity of the Source per turn. The
                    # claim is made here, under the exclusion this call is admitted in,
                    # so no concurrent request or config change slips between them.
                    claim = getattr(request, "pin_identity_claim", None)
                    if hosted and (claim is None or not claim(identity, bool(hosted.in_flight))):
                        raise _pin_unavailable()
                else:
                    # Native Codex, Claude, and OpenCode callers do not have a
                    # portable provenance record. Keep only opaque values observed
                    # under this exact Source identity; unknown, evicted, and
                    # ambiguous values fail safe.
                    attempt_request = filter_opaque_history(
                        request,
                        protocol=getattr(request, "protocol", ""),
                        identity=identity,
                        registry=self.opaque_provenance,
                    )
                    if pasts := compacted_pasts(attempt_request):
                        attempt_request = without_compacted_pasts(
                            attempt_request, pasts - self._pasts_to_ask(source, attempt_request))
                if fast_catalog is not None:
                    # Read on this final snapshot: a hop asks for the fast tier only
                    # where its exact Source and model can carry the field.
                    fast_body = fast_catalog.body_for(source, model_id, getattr(request, "protocol", None))
                    if fast_body is not None:
                        attempt_request = _with_body_fields(attempt_request, fast_body)
                if short_first_byte and isinstance(attempt_request, ModelHubRequest):
                    attempt_request = attempt_request.with_payload(dict(attempt_request), short_first_byte=True)
                if recovery_request is not None and getattr(request, "buffer_responses", False):
                    if recovery_request.resending:
                        if not await asyncio.to_thread(operator.eq, attempt_request, recovery_request.buffered_body):
                            raise _InvocationPlanChanged
                    else:
                        recovery_request.buffered_body = attempt_request
                if self._engine_synced:
                    if recovery_request is not None and recovery_request.expired:
                        raise _RecoveryWindowClosed
                    generation = self._reserve_settlement_generation(source.id, source=source, model_id=model_id)
                    question = asking if asking and (asking.source_id, asking.model_id) == (source.id, model_id) else None
                    if not self.recovery.claim(source, model_id, generation, question=question):
                        raise _InvocationPlanChanged
                    # Lock order matches config sync. The adapter hands exclusion
                    # back only after owning the transport that sync must drain.
                    try:
                        return await self._engine_call(self.adapter.invoke(
                            source.id, model_id, attempt_request, stream, backend, on_admitted=admitted,
                        ))
                    except ModelHubError:
                        if admission_confirmed or source.credential_ref not in self.recovery.unreadable():
                            raise
                        # The engine this call started runs without the Source: plan again, now knowing it.
                        raise _InvocationPlanChanged from None
            except BaseException:
                self.recovery.release(source.id, model_id, generation)
                raise
            finally:
                if not admission_confirmed:
                    # A completed local engine failure may return without a
                    # transport or on_admitted. It owns neither an attempt nor
                    # a half-open slot after this call, even on normal return.
                    self.recovery.release(source.id, model_id, generation)
                release_exclusion()
            # A canceled configuration transaction left reconciliation pending.
            # Use its existing owner outside the lock, then revalidate the plan.
            await self._prepare_engine_for_demand()

    def _pasts_to_ask(self, source: ModelHubSourceConfig, request: Mapping[str, Any]) -> frozenset[str]:
        """The compacted histories this Source may read: OpenAI itself says if one is another account's.

        Any other provider cannot read them, and might not say so."""

        if source.vendor != "openai" or not (
            source.kind == "subscription" or source.base_url is None
            or is_official_api_key_endpoint(source.vendor, source.base_url)
        ):
            return frozenset()
        identity = identity_digest(source)
        return frozenset(
            past for past in compacted_pasts(request) if not self.refused_pasts.accepts(identity, past, identity))

    async def _invoke(
        self,
        *,
        source: ModelHubSourceConfig,
        model_id: str,
        request: Mapping[str, Any],
        stream: bool,
        backend: str,
        requested_model_id: str,
        excluded_source_ids: set[str],
        excluded_hops: set[tuple[str, str]] | None = None,
        supply_channel: Literal["hub"] | None = None,
        exact_retry: bool = False,
        on_admitted: Callable[[int, bool], None] | None = None,
        recovery_request: RecoveryRequest | None = None,
        hosted: HostedContent = HostedContent(),
        fast_catalog: FastModeCatalog | None = None,
    ) -> tuple[InvokeHandle, Optional[RawCallOutcome], asyncio.CancelledError | None]:
        """``fast_catalog`` asks each attempt that can carry it for its vendor's fast
        tier (docs/plans/fast-mode.md); a fast attempt refused before any output is
        retried once on the same hop at the standard tier, and only that retry's
        outcome reaches classification. Whether the tier ran is the response's to
        say, recorded by the gateway when the call settles."""

        acquired_handle: InvokeHandle | None = None
        generation: int | None = None
        asked_pasts = self._pasts_to_ask(source, request) if backend != "vibey" else frozenset()

        wait = getattr(request, "vibey_stream", None)

        def admitted(value: int, listed: bool) -> None:
            nonlocal generation
            generation = value
            if wait is not None:
                wait.waiting_for = "connection"
            if on_admitted is not None:
                on_admitted(value, listed)

        async def meter_observed(
            observed: ProtocolSSEState | None,
            outcome: RawCallOutcome | None,
        ) -> None:
            await self._meter_call(
                source_id=source.id,
                model_id=model_id,
                outcome=outcome,
                observed=observed,
            )

        async def meter_available_outcome(
            handle: InvokeHandle,
        ) -> RawCallOutcome | None:
            if handle.stream is not None and not handle.outcome_available:
                return None
            outcome = await self._engine_call(handle.outcome())
            await meter_observed(handle.observed, outcome)
            return outcome

        async def invoke_and_meter_bodyless() -> tuple[InvokeHandle, Optional[RawCallOutcome]]:
            nonlocal acquired_handle
            if wait is not None:
                wait.select_hop(source.id)
            try:
                handle = await self._invoke_admitted(
                    source=source,
                    model_id=model_id,
                    requested_model_id=requested_model_id,
                    request=request,
                    stream=stream,
                    backend=cast(BackendName, backend),
                    excluded_source_ids=excluded_source_ids,
                    excluded_hops=excluded_hops,
                    supply_channel=supply_channel,
                    exact_retry=exact_retry,
                    on_admitted=admitted,
                    recovery_request=recovery_request,
                    hosted=hosted,
                    fast_catalog=fast_catalog,
                )
            except InvokeCancelledError as cancelled:
                await meter_observed(cancelled.observed, None)
                raise
            finally:
                if wait is not None:
                    wait.waiting_for = "free_slot"
            acquired_handle = handle
            if handle.stream is not None:
                # The body is the gateway's to forward, so the tokens in it are the
                # gateway's to meter.
                return handle, None
            outcome = await meter_available_outcome(handle)
            assert outcome is not None
            return handle, outcome

        attempt_task = asyncio.create_task(invoke_and_meter_bodyless())
        cancelled: asyncio.CancelledError | None = None
        try:
            handle, outcome = await asyncio.shield(attempt_task)
        except asyncio.CancelledError as caught:
            cancelled = caught
            # Upstream inference is cancellable even after transport admission.
            # Only an acquired handle's finite settlement must outlive its caller.
            if acquired_handle is None:
                attempt_task.cancel()
            try:
                handle, outcome = await await_owned_task(attempt_task)
            except BaseException:
                self.recovery.release(source.id, model_id, generation)
                raise caught

        if cancelled is not None and handle.stream is not None:
            async def close_and_meter_observed_stream() -> RawCallOutcome | None:
                await handle.close_stream()
                outcome = await meter_available_outcome(handle)
                if outcome is None:
                    await meter_observed(handle.observed, None)
                return outcome

            cleanup_task = asyncio.create_task(close_and_meter_observed_stream())
            try:
                outcome = await await_owned_task(cleanup_task)
            except BaseException:
                self.recovery.release(source.id, model_id, generation)
                raise cancelled

        if (
            cancelled is None and asked_pasts and not (recovery_request and recovery_request.resending) and outcome is not None
            and outcome.rejection is not None and outcome.rejection.foreign_encrypted_content
        ):
            # Another account compacted this chat. Once more without that part, and without it from now on.
            identity = identity_digest(source)
            for past in asked_pasts:
                self.refused_pasts.observe(identity, past, identity)
            self.recovery.release(source.id, model_id, generation)
            return await self._invoke(
                source=source, model_id=model_id, request=request, stream=stream, backend=backend,
                requested_model_id=requested_model_id, excluded_source_ids=excluded_source_ids,
                excluded_hops=excluded_hops, supply_channel=supply_channel, exact_retry=True, on_admitted=on_admitted,
                recovery_request=recovery_request, hosted=hosted, fast_catalog=fast_catalog,
            )
        if (
            cancelled is None and not (recovery_request and recovery_request.resending)
            and _fast_tier_refused(outcome)
            and _asks_fast_tier(fast_catalog, source, model_id, request)
        ):
            # The fast tier is an upgrade, not a requirement: an account without
            # it (no usage credits, an organization that disabled it, its own
            # rate limit) is still served at the standard tier, and the refusal
            # never reads as the Source failing.
            logger.info(
                "Model Hub fast tier refused before output; retrying at the standard tier",
                extra={"source_id": source.id, "model_id": model_id, "http_status": outcome.http_status},
            )
            self.recovery.release(source.id, model_id, generation)
            return await self._invoke(
                source=source,
                model_id=model_id,
                request=request,
                stream=stream,
                backend=backend,
                requested_model_id=requested_model_id,
                excluded_source_ids=excluded_source_ids,
                excluded_hops=excluded_hops,
                supply_channel=supply_channel,
                exact_retry=True,
                on_admitted=on_admitted,
                recovery_request=recovery_request,
                hosted=hosted,
            )
        return handle, outcome, cancelled

    async def _fast_mode_catalog_for(self, request: Mapping[str, Any]) -> FastModeCatalog | None:
        """The fast-tier index for a request that asks for one, else None."""

        if getattr(request, "speed", None) != FAST_SPEED:
            return None
        return await asyncio.to_thread(self._load_fast_mode_catalog)

    def _load_fast_mode_catalog(self) -> FastModeCatalog:
        """Read the fast-tier index and keep it for payloads built on the loop. Reads files: off the loop only."""

        self._fast_mode_catalog = load_fast_mode_catalog()
        return self._fast_mode_catalog

    async def _settle_cancelled_attempt(
        self,
        *,
        source: ModelHubSourceConfig,
        source_model_id: str,
        requested_model_id: str,
        backend: BackendName,
        outcome: RawCallOutcome,
        decision: ResolutionDecision,
        settlement_generation: int,
        attempt_observer: Optional[AttemptObserver],
        thread_attempt: bool = False,
    ) -> None:
        """Persist facts from an upstream call that beat downstream cancellation."""

        if attempt_observer is not None:
            attempt_observer(
                source.id,
                source_model_id,
                "hub",
                False,
                outcome,
                decision,
                (),
                (),
                HopOrigin(source.vendor, source.protocol, source_model_id, source.id, identity_digest(source))
                if backend == "vibey"
                else None,
            )
        if not thread_attempt and (
            decision.action == "fallback"
            or (decision.action == "surface" and outcome.stream_started and decision.reason is not None)
        ):
            await self._settle_fallback_source(
                source,
                decision,
                backend=backend,
                model_id=requested_model_id, target_model_id=source_model_id,
                settlement_generation=settlement_generation,
                outcome=outcome,
            )
        elif decision.action == "return" and self._verified_recovery_outcome(outcome):
            await self._record_recovery_success(
                source.id, settlement_generation, backend=backend, model_id=requested_model_id, target_model_id=source_model_id,
            )
        self.recovery.release(source.id, source_model_id, settlement_generation)

    async def _meter_call(
        self,
        *,
        source_id: str,
        model_id: str,
        outcome: RawCallOutcome | None,
        observed: ProtocolSSEState | None,
        at: datetime | None = None,
    ) -> None:
        """Fold one bodyless upstream call into the usage ledger, best-effort.

        This is the resolver's half of metering. A call that ends here has no body
        to hand onward — a terminal error, or a buffered response the resolver
        itself consumed — so the gateway will never see its token report, and for
        an error the resolver may not even name this Source in what it raises. A
        vendor that reported tokens billed for them whether or not the call ended
        well, and every hop of a failover chain that reported tokens billed the
        Source it was made against, not the one that finally served the turn.

        The population split with the gateway is ``handle.stream is not None``
        one frame above: a call either hands its body onward or it does not, so
        each call is metered exactly once and none is missed.

        The ledger read-modify-write is file I/O, so it runs off the event loop;
        metering is a report, never a control input, and a ledger failure must not
        change the outcome the caller sees.

        Which is also why the write is the writer's and not this call's: a resolve
        cancelled downstream cannot discard an accepted report. Acceptance is
        synchronous and memory-visible; the five-second durable batch never holds
        up the response or the next failover hop. Shutdown drains the writer.

        ``at`` is when the call ended, when its caller settles it later than that.
        """

        if outcome is not None and outcome.engine_auth_unavailable:
            self._request_subscription_check()
        usage = _call_usage(outcome, observed)
        # The tier the response named prices its tokens; Avibe never assumes one.
        tier = outcome.served_tier if outcome is not None else None
        if tier is None and observed is not None:
            tier = observed.served_tier
        reached_model = (
            outcome is not None
            and (outcome.kind is RawOutcomeKind.SUCCESS or outcome.stream_started)
        ) or (observed is not None and observed.reached_model)
        if usage is None and not reached_model:
            return
        self.usage_writer.record(
            source_id=source_id,
            model_id=model_id,
            usage=usage,
            at=at or self.now(),
            speed=tier,
        )

    async def _classify_source_outcome(
        self,
        source: ModelHubSourceConfig,
        outcome: RawCallOutcome,
        *,
        inventory_member: bool = True,
    ) -> ResolutionDecision:
        """Apply the credential-capability branch of the section 4.3 matrix once."""

        decision = classify_outcome(outcome, inventory_member=inventory_member)
        if decision.action != "refresh":
            return decision
        return await self._classify_credential_outcome(
            source.credential_ref,
            outcome,
            decision=decision,
        )

    async def _classify_credential_outcome(
        self,
        credential_ref: Optional[str],
        outcome: RawCallOutcome,
        *,
        decision: Optional[ResolutionDecision] = None,
        inventory_member: bool = True,
    ) -> ResolutionDecision:
        """Resolve one credential failure using its exact refresh capability."""

        decision = decision or classify_outcome(outcome, inventory_member=inventory_member)
        if decision.action != "refresh":
            return decision
        if not credential_ref:
            raise ModelHubError("engine_down", status=503)
        refreshable = await self._engine_call(
            self.adapter.credential_supports_refresh(credential_ref)
        )
        if refreshable:
            if outcome.stream_started:
                return ResolutionDecision(
                    "surface",
                    error_code="stream_interrupted",
                )
            return decision
        if outcome.stream_started:
            return ResolutionDecision(
                "surface",
                reason="credential_revoked",
                error_code="stream_interrupted",
            )
        return ResolutionDecision("fallback", reason="credential_revoked")

    async def resolve(
        self,
        *,
        backend: str,
        model_id: str,
        request: Mapping[str, Any],
        stream: bool = False,
        supply_channel: Literal["hub"] | None = None,
        attempt_observer: Optional[AttemptObserver] = None,
        recovery_request: RecoveryRequest | None = None,
        exact_replay: ResolvedInvocation | None = None,
    ) -> ResolvedInvocation:
        if backend not in MODEL_HUB_BACKENDS:
            raise ModelHubError("mapping_target_unavailable")
        pinned_hop = _pinned_hop(request, backend)
        thread_attempt = (
            pinned_hop is not None
            and getattr(request, "protocol", None) == "anthropic"
            and thread_mode(request) in ("continue", "create")
        )
        hosted = (
            # A walk of the whole history, so off the controller loop.
            await asyncio.to_thread(
                hosted_content, request, getattr(request, "protocol", ""), pinned=pinned_hop is not None,
            )
            if backend == "vibey"
            else HostedContent()
        )
        if hosted and pinned_hop is None:
            # Vibey pins every request carrying Source-specific hosted content,
            # so unpinned content has no correct hop: refuse it before anything runs.
            raise ModelHubError(
                "hosted_content_unpinned", status=422, turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
            )
        # A question goes out once: a fast tier that refuses would need a second call at the standard one.
        asks = recovery_request is not None and recovery_request.asking is not None
        fast_catalog = None if asks else await self._fast_mode_catalog_for(request)
        engine_prepared = False
        # An entirely unsupported Google request must not reconcile the engine
        # or custody. Supported hops drain the journal in demand preparation.
        google_preflight = backend == "vibey" and getattr(request, "protocol", None) == "google"
        if not google_preflight and self.revocations.list():
            try:
                await self._ensure_engine_synced()
            except ModelHubError:
                # Cleanup remains durable and must not invent a supply failure.
                pass
            else:
                engine_prepared = True
        async with self._mutation_lock:
            config = self.store.load()
            unavailable = await self._read_unavailable_native_sources(config, backend, required=supply_channel is None)
            resolution = self._invocation_resolution(
                config, cast(BackendName, backend), model_id, supply_channel, request=request,
                unavailable_source_ids=unavailable,
                asking=recovery_request.asking if recovery_request is not None else None,
            )
        event_agent = cast(EventAgent, backend)
        candidate_hops = list(resolution.candidate_hops)
        if exact_replay is not None and not any(
            (hop.source_id, hop.model_id) == (exact_replay.source_id, exact_replay.model_id) for hop in candidate_hops
        ):
            raise _InvocationPlanChanged
        if pinned_hop is not None and all((hop.source_id, hop.model_id) != pinned_hop for hop in candidate_hops):
            # Cooling down, removed, or no longer this route's hop: refused
            # before anything is invoked, and never waited out.
            raise _pin_unavailable()
        if not candidate_hops:
            projection_config, projection_resolution = config, resolution
            if supply_channel is not None:
                projection_config, projection_resolution = self._inspect_terminal_chain(
                    unavailable_source_ids=unavailable,
                    backend=cast(BackendName, backend),
                    model_id=model_id, reasoning_effort=_routing_effort(request), request=request,
                )
            # A request that attempted in an earlier walk exhausted those attempts.
            attempted = recovery_request is not None and recovery_request.attempt_count > 0
            turn_outcome = (
                self._produce_exhausted_terminal_outcome
                if attempted
                else self._produce_no_candidate_terminal_outcome
            )(
                config=projection_config,
                resolution=projection_resolution,
                last_upstream_failure=(
                    recovery_request.last_upstream_failure if recovery_request is not None else None
                ),
                quota_cut=self._request_quota_cut(
                    request, recovery_request, projection_resolution,
                    recovery_request.quota_cut if recovery_request is not None else None,
                ),
            )
            facts = turn_outcome.supply_facts
            if facts is None:
                raise AssertionError("no-candidate outcome must carry supply facts")
            expired = recovery_request is not None and recovery_request.expired
            raise ModelHubError(
                RECOVERY_EXHAUSTED_CODE if expired else "mapping_target_unavailable",
                status=409,
                supply_state=facts.supply_state,
                data=_recovery_cause(recovery_request.reason) if expired else None,
                blockers=exact_hop_blockers(projection_resolution),
                turn_outcome=turn_outcome,
            )

        # Finish the ordinary walk first (a healthy backup may answer at once).
        # A later make-up walk can only re-admit the exact short-cut pairs;
        # never retry an unrelated hard failure along with them.
        patient_walk = bool(recovery_request and recovery_request.owed_hops and exact_replay is None)
        failed_source: Optional[ModelHubSourceConfig] = None
        failed_reason: Optional[EventReason] = None
        last_upstream_failure = (
            recovery_request.last_upstream_failure if recovery_request is not None else None
        )
        quota_cut = recovery_request.quota_cut if recovery_request is not None else None
        window_closed = False
        non_retryable_failure = False
        attempted = False
        refused_sources: dict[str, str] = {}
        only_refusals = not (recovery_request and recovery_request.attempt_count)
        globally_blocked_source_ids: set[str] = set()
        unsupported_hops: set[tuple[str, str]] = set(recovery_request.unoffered_hops) if recovery_request else set()
        failed_hops: set[tuple[str, str]] = set()
        unsupported_reason: str | None = None
        effort_rejected_sources: list[str] = []
        while True:
            async with self._mutation_lock:
                if recovery_request is not None and recovery_request.expired:
                    window_closed = not non_retryable_failure
                    break
                config = self.store.load()
                unavailable = await self._read_unavailable_native_sources(config, backend, required=supply_channel is None)
                resolution = self._invocation_resolution(
                    config, cast(BackendName, backend), model_id, supply_channel, request=request,
                    unavailable_source_ids=unavailable,
                    asking=recovery_request.asking if recovery_request is not None else None,
                )
                inspection = next(
                    (
                        hop for hop in resolution.candidate_hops
                        if not hop.excluded_by(globally_blocked_source_ids, unsupported_hops | failed_hops)
                        and (not patient_walk or (hop.source_id, hop.model_id) in recovery_request.owed_hops)
                        and (exact_replay is None or (hop.source_id, hop.model_id)
                             == (exact_replay.source_id, exact_replay.model_id))
                        and (pinned_hop is None or (hop.source_id, hop.model_id) == pinned_hop)
                    ),
                    None,
                )
            if inspection is None:
                break
            source = inspection.source
            target_model = inspection.model_id
            if source is None or target_model is None:
                raise AssertionError("runnable hop must have an exact identity")
            verification_pending = source.verification_pending
            identity = identity_digest(source)
            if exact_replay is not None and identity != exact_replay.source_identity:
                raise _InvocationPlanChanged
            origin = (
                HopOrigin(
                    source.vendor, source.protocol, target_model, source.id, identity,
                    await asyncio.to_thread(HopOrigin.classify_source, source.kind, source.vendor, source.base_url),
                )
                if backend == "vibey" else None
            )
            if source.supply_channel == "native_cli":
                self._emit_switch(
                    agent=event_agent,
                    model_id=model_id,
                    failed_source=failed_source,
                    failed_reason=failed_reason,
                    source=source,
                )
                return ResolvedInvocation(
                    backend=cast(BackendName, backend),
                    requested_model_id=model_id,
                    source_id=source.id,
                    source_label=source.display_name,
                    model_id=target_model,
                    handle=None,
                    outcome=None,
                    supply_channel="native_cli",
                )
            settlement_generation = None
            inventory_member = True

            def admitted(generation: int, listed: bool) -> None:
                nonlocal attempted, settlement_generation, inventory_member
                attempted = True
                settlement_generation = generation
                inventory_member = listed
                if recovery_request is not None:
                    recovery_request.sent = True
                    recovery_request.claim = source.id, target_model, generation
                    recovery_request.owed_hops.discard((source.id, target_model))
                    recovery_request.attempt_count += 1
                    recovery_request.source_id = source.id
                    recovery_request.publish("attempting")
                if attempt_observer is not None:
                    attempt_observer(
                        source.id,
                        target_model,
                        "hub",
                        False,
                        None,
                        None,
                        (),
                        (),
                        origin,
                    )

            try:
                if backend == "vibey":
                    reason = _google_admission_skip_reason(
                        getattr(request, "protocol", None), source.protocol, target_model, stream,
                    )
                    if reason is not None:
                        raise _InvocationUnsupported(reason)
                if self._effort_refused(source, target_model, request):
                    effort_rejected_sources.append(source.id)
                    raise _InvocationUnsupported("effort_unsupported")
                if pinned_hop is not None and getattr(request, "protocol", None) != source.protocol:
                    # Native content is never translated: the pinned hop must speak the request's protocol.
                    raise _pin_unavailable()
                if recovery_request is None or self._engine_was_ready:
                    with self._says_when_the_engine_is_replaced(recovery_request):
                        await self._prepare_engine_for_demand(already_synced=engine_prepared)
                else:
                    await self._wait_for_the_first_engine(recovery_request.observer)
                engine_prepared = True
                handle, outcome, cancelled = await self._invoke(
                    source=source,
                    model_id=target_model,
                    request=request,
                    stream=stream,
                    backend=backend,
                    requested_model_id=model_id,
                    excluded_source_ids=globally_blocked_source_ids,
                    excluded_hops=unsupported_hops | failed_hops,
                    supply_channel=supply_channel,
                    exact_retry=exact_replay is not None or patient_walk,
                    on_admitted=admitted,
                    recovery_request=recovery_request,
                    hosted=hosted,
                    fast_catalog=fast_catalog,
                )
            except _InvocationUnsupported as skipped:
                if exact_replay is not None:
                    raise
                if pinned_hop is not None:
                    # Normal routing would skip this hop; a pinned request cannot.
                    raise _pin_unavailable() from None
                unsupported_reason = skipped.reason
                unsupported_hops.add((source.id, target_model))
                logger.info(
                    "Model Hub skipped unsupported hop: %s", skipped.reason,
                    extra={"reason": skipped.reason, "source_id": source.id, "model_id": target_model},
                )
                continue
            except _InvocationPlanChanged:
                if exact_replay is not None:
                    raise
                continue
            except _RecoveryWindowClosed:
                window_closed = not non_retryable_failure
                break
            if outcome is None:
                if cancelled is not None:
                    self.recovery.release(source.id, target_model, settlement_generation)
                    raise cancelled
                self._emit_switch(
                    agent=event_agent,
                    model_id=model_id,
                    failed_source=failed_source,
                    failed_reason=failed_reason,
                    source=source,
                )
                return ResolvedInvocation(
                    backend=cast(BackendName, backend),
                    requested_model_id=model_id,
                    source_id=source.id,
                    source_label=source.display_name,
                    model_id=target_model,
                    handle=handle,
                    outcome=None,
                    credential_ref=source.credential_ref,
                    settlement_generation=settlement_generation,
                    verification_pending=verification_pending,
                    origin=origin,
                    source_identity=identity,
                    thread_attempt=thread_attempt,
                    hosted_calls=frozenset(tool for tool, _type in hosted.calls),
                    fast_requested=_asks_fast_tier(fast_catalog, source, target_model, request),
                    routing_effort=_routing_effort(request),
                    inventory_member=inventory_member,
                )
            decision = await self._classify_source_outcome(source, outcome, inventory_member=inventory_member)
            if decision.reason == "model_unavailable" and (exact_replay is not None or getattr(request, "plain_thread_recovery", False)):
                # This exact resend has no traversal budget; preserve the terminal
                # request-error behavior without manufacturing a Source settlement.
                decision = ResolutionDecision("surface", error_code="upstream_request_invalid", downstream_status=400)
            if getattr(request, "plain_thread_recovery", False):
                outcome = replace(outcome, upstream_detail=None)
                walks = getattr(getattr(request, "vibey_stream", None), "last_source", None) and outcome.kind is not RawOutcomeKind.TIMEOUT
                if decision.action in {"refresh", "fallback"} and not walks:
                    # The caller has already spent its one recovery send. An unpinned one goes on past a Source that
                    # refuses at once, which costs no wait; the silent one stands last.
                    decision = replace(decision, action="surface", error_code="stream_interrupted")
            learned = await self._learn_capability_evidence(source, target_model, request, outcome)
            if cancelled is not None:
                await self._settle_cancelled_attempt(
                    source=source,
                    source_model_id=target_model,
                    requested_model_id=model_id,
                    backend=cast(BackendName, backend),
                    outcome=outcome,
                    decision=decision,
                    settlement_generation=settlement_generation,
                    thread_attempt=thread_attempt,
                    attempt_observer=attempt_observer,
                )
                raise cancelled
            if exact_replay is not None and decision.action in {"refresh", "fallback"}:
                # A replacement that fails before its first byte is final too.
                decision = replace(decision, action="surface", error_code=decision.error_code or "stream_interrupted")
            if decision.action == "refresh":
                self.recovery.release(source.id, target_model, settlement_generation)
                # The engine refreshes its credential internally; L2 retries the
                # exact same source once and never falls through on a second 401.
                try:
                    handle, outcome, cancelled = await self._invoke(
                        source=source,
                        model_id=target_model,
                        request=request,
                        stream=stream,
                        backend=backend,
                        requested_model_id=model_id,
                        excluded_source_ids=globally_blocked_source_ids,
                        excluded_hops=unsupported_hops | failed_hops,
                        supply_channel=supply_channel,
                        exact_retry=True,
                        on_admitted=admitted,
                        recovery_request=recovery_request,
                        hosted=hosted,
                        fast_catalog=fast_catalog,
                    )
                except _InvocationPlanChanged:
                    if attempt_observer is not None:
                        attempt_observer(source.id, target_model, "hub", False, outcome, decision, (), (), origin)
                    continue
                except _RecoveryWindowClosed:
                    window_closed = not non_retryable_failure
                    break
                if outcome is None:
                    if cancelled is not None:
                        self.recovery.release(source.id, target_model, settlement_generation)
                        raise cancelled
                    self._emit_switch(
                        agent=event_agent,
                        model_id=model_id,
                        failed_source=failed_source,
                        failed_reason=failed_reason,
                        source=source,
                    )
                    return ResolvedInvocation(
                        backend=cast(BackendName, backend),
                        requested_model_id=model_id,
                        source_id=source.id,
                        source_label=source.display_name,
                        model_id=target_model,
                        handle=handle,
                        outcome=None,
                        credential_ref=source.credential_ref,
                        settlement_generation=settlement_generation,
                        verification_pending=verification_pending,
                        origin=origin,
                        source_identity=identity,
                        thread_attempt=thread_attempt,
                        hosted_calls=frozenset(tool for tool, _type in hosted.calls),
                        fast_requested=_asks_fast_tier(fast_catalog, source, target_model, request),
                        routing_effort=_routing_effort(request),
                        inventory_member=inventory_member,
                    )
                decision = classify_outcome(outcome, refresh_attempted=True, inventory_member=inventory_member)
                learned = await self._learn_capability_evidence(source, target_model, request, outcome)
                if cancelled is not None:
                    await self._settle_cancelled_attempt(
                        source=source,
                        source_model_id=target_model,
                        requested_model_id=model_id,
                        backend=cast(BackendName, backend),
                        outcome=outcome,
                        decision=decision,
                        settlement_generation=settlement_generation,
                        thread_attempt=thread_attempt,
                        attempt_observer=attempt_observer,
                    )
                    raise cancelled
            if attempt_observer is not None and settlement_generation is not None:
                attempt_observer(
                    source.id,
                    target_model,
                    "hub",
                    False,
                    outcome,
                    decision,
                    (),
                    (),
                    origin,
                )
            if decision.action == "return":
                if self._verified_recovery_outcome(outcome):
                    await self._record_recovery_success(
                        source.id, settlement_generation, backend=cast(BackendName, backend), model_id=model_id, target_model_id=target_model,
                    )
                elif outcome.kind is RawOutcomeKind.SUCCESS:
                    self._log_skipped_route_verification("no_protocol_evidence", backend, model_id, settlement_generation)
                await self._verify_successful_source(
                    source.id, source.credential_ref, verification_pending, outcome,
                )
                self.recovery.release(source.id, target_model, settlement_generation)
                self._emit_switch(
                    agent=event_agent,
                    model_id=model_id,
                    failed_source=failed_source,
                    failed_reason=failed_reason,
                    source=source,
                )
                return ResolvedInvocation(
                    backend=cast(BackendName, backend),
                    requested_model_id=model_id,
                    source_id=source.id,
                    source_label=source.display_name,
                    model_id=target_model,
                    handle=handle,
                    outcome=outcome,
                    credential_ref=source.credential_ref,
                    settlement_generation=settlement_generation,
                    verification_pending=verification_pending,
                    origin=origin,
                    source_identity=identity,
                    fast_requested=_asks_fast_tier(fast_catalog, source, target_model, request),
                    routing_effort=_routing_effort(request),
                    inventory_member=inventory_member,
                )
            if (
                pinned_hop is not None
                and decision.action == "surface"
                and not outcome.stream_started
                and learned is not None
                and learned.feature.kind == "hosted_tool"
            ):
                # A narrow hosted-content rule named this refusal and recorded
                # its evidence: the pinned hop cannot take this content, so the
                # request goes back to Vibey for its portable form.
                self.recovery.release(source.id, target_model, settlement_generation)
                raise _pin_unavailable(learned, source.id)
            if decision.action == "surface":
                self.recovery.release(source.id, target_model, settlement_generation)
                # A final replacement has no resend budget, but a real 429,
                # credential refusal, etc. still settles the Source normally.
                settle_source = (outcome.stream_started or exact_replay is not None) and decision.reason is not None
                # Plain recovery ends here without a Source transition; report that fact even before byte one.
                source_transition_persisted = False if settle_source or getattr(request, "plain_thread_recovery", False) else None
                # The admitted request may have taken minutes. Refresh terminal
                # evidence before settlement, never after its commit.
                unavailable = await self._read_unavailable_native_sources(self.store.load(), backend)
                if settle_source and not thread_attempt:
                    _reason, source_transition_persisted = await self._settle_fallback_source(
                        source,
                        decision,
                        backend=cast(BackendName, backend),
                        model_id=model_id, target_model_id=target_model,
                        settlement_generation=settlement_generation,
                        outcome=outcome,
                    )
                raise ModelHubError(
                    decision.error_code or outcome.error_code or "engine_down",
                    origin=(
                        origin if settlement_generation is not None
                        and terminal_outcome_category(outcome, decision) != "engine_down"
                        else None
                    ),
                    data={"thread_error_fields": dict(outcome.thread_error_fields)} if thread_attempt and outcome.thread_error_fields else None,
                    local_error_detail=format_os_errno(outcome.os_errno),
                    # Preserve a definite size refusal for Vibey's byte ladder. Other callers still see
                    # the generic request error, and Source settlement does not change.
                    status=413 if (backend == "vibey" and outcome.http_status == 413
                                   and decision.error_code == "upstream_request_invalid") else decision.downstream_status or (
                        outcome.http_status
                        if outcome.http_status is not None and 400 <= outcome.http_status <= 599
                        else 502
                    ),
                    turn_outcome=self._produce_attempt_terminal_outcome(
                        unavailable_source_ids=unavailable,
                        backend=cast(BackendName, backend),
                        model_id=model_id,
                        source_id=source.id,
                        source_model_id=target_model,
                        reasoning_effort=_routing_effort(request),
                        outcome=outcome,
                        decision=decision,
                        source_transition_persisted=source_transition_persisted,
                        inventory_member=inventory_member,
                    ),
                )
            alone = decision.action == "fallback" and recovery_request is not None and await self._refused_alone(
                request, source.id, target_model, backend=backend, model_id=model_id, decision=decision, outcome=outcome)
            if decision.action == "fallback" and pinned_hop is not None:
                if thread_attempt:
                    self.recovery.release(source.id, target_model, settlement_generation)
                    error = _pin_unavailable()
                    if not hosted.in_flight and outcome.kind in (RawOutcomeKind.NETWORK_ERROR, RawOutcomeKind.TIMEOUT):
                        # A hint, not an admission. After a long wait the launch chain may be stale.
                        try:
                            async with self._mutation_lock:
                                config = self.store.load()
                                current = self._invocation_resolution(
                                    config, backend, model_id, supply_channel, request=request,
                                    unavailable_source_ids=await self._read_unavailable_native_sources(config, backend),
                                )
                            error.data["alternative"] = any(
                                h.source_id != source.id and not self._effort_refused(h.source, h.model_id, request)
                                for h in current.candidate_hops
                            )
                        except Exception:
                            pass  # No hint: preserve the original pinned handback.
                    raise error
                # A failure normal routing would fail over from. The Source's
                # health is settled as usual; the request goes back to Vibey,
                # which re-renders it in portable form and sends it unpinned.
                await self._settle_fallback_source(
                    source,
                    decision,
                    backend=cast(BackendName, backend),
                    model_id=model_id, target_model_id=target_model,
                    settlement_generation=settlement_generation,
                    outcome=outcome, alone=alone,
                )
                raise _pin_unavailable()
            if decision.action == "fallback":
                unoffered = decision.reason == "model_unavailable"
                non_retryable_failure |= decision.reason not in RETRY_DELAYS and not unoffered
                stream_wait = getattr(request, "vibey_stream", None)
                if recovery_request is not None and stream_wait is not None and stream_wait.early_cut:
                    stream_wait.early_cut = False
                    stream_wait.cut_hops.add((source.id, target_model))
                    recovery_request.owed_hops.add((source.id, target_model))
                if recovery_request is not None:
                    if decision.reason in RETRY_DELAYS or recovery_request.owed_hops:
                        recovery_request.start(after_first_byte_cut=bool(recovery_request.owed_hops))
                    if decision.reason in RETRY_DELAYS:
                        recovery_request.reason = decision.reason
                    elif unoffered:
                        recovery_request.unoffered_hops.add((source.id, target_model))
                    else:
                        recovery_request.non_retryable_failure = True
                # The newest refusal wins even without text: an older message
                # would name a response that did not end this request. A Source
                # that has no such model ends nothing while another one failed.
                if only_refusals or not unoffered:
                    last_upstream_failure = self._upstream_failure(
                        source.display_name, outcome, source_id=source.id,
                        model_id=target_model, inventory_member=inventory_member,
                    )
                    quota_cut = quota_cut_or_none(
                        lambda: attempt_quota_cut(
                            decision, outcome, requested_model=model_id, source_id=source.id,
                            source_label=source.display_name,
                            reset_at=self.recovery.quota_until(
                                source.id, target_model, decision, outcome, generation=settlement_generation,
                            ),
                        ),
                        context=f"backend={backend} source={source.id}",
                    )
                if recovery_request is not None:
                    recovery_request.last_upstream_failure = last_upstream_failure
                    recovery_request.quota_cut = quota_cut
                event_reason, _persisted = await self._settle_fallback_source(
                    source,
                    decision,
                    backend=cast(BackendName, backend),
                    model_id=model_id, target_model_id=target_model,
                    settlement_generation=settlement_generation,
                    outcome=outcome,
                    recovery_request=recovery_request, alone=alone,
                )
                if event_reason == "model_unavailable":
                    unsupported_hops.add((source.id, target_model))
                elif event_reason == "request_refused":
                    globally_blocked_source_ids.add(source.id)
                    refused_sources[source.id] = source.display_name
                else:
                    # Skip this attempted pair for the walk, but keep it in terminal
                    # supply facts even if it recovers while a later hop runs.
                    failed_hops.add((source.id, target_model))
                    only_refusals = False
                failed_source = source
                failed_reason = event_reason
                continue
            raise ModelHubError(
                decision.error_code or "engine_down",
                status=502,
                turn_outcome=ENGINE_DOWN_TURN_OUTCOME,
                local_error_detail=format_os_errno(outcome.os_errno),
            )
        if exact_replay is not None:
            raise _InvocationPlanChanged
        if pinned_hop is not None:
            # The pinned hop left the route or its recovery window closed.
            raise _pin_unavailable()
        if (
            unsupported_reason == "effort_unsupported"
            and failed_source is None
            and await self._effort_capable_hop_may_recover(backend, model_id, supply_channel, request)
        ):
            # A hop that does not refuse this effort is only blocked for now:
            # the request waits for it like any other, rather than ending here.
            unsupported_reason = None
        if unsupported_reason is not None and failed_source is None:
            # No upstream attempt exists. Exhaustion would invent a failed
            # attempt (and a retryable supply state) for a local limitation.
            raise ModelHubError(
                unsupported_reason,
                status=422,
                turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
                data=(
                    {
                        "effort": wire_effort(request, getattr(request, "protocol", "")),
                        "source_ids": list(dict.fromkeys(effort_rejected_sources)),
                    }
                    if unsupported_reason == "effort_unsupported"
                    else None
                ),
            )
        final_config, final_resolution = self._inspect_terminal_chain(
            unavailable_source_ids=unavailable,
            backend=cast(BackendName, backend), model_id=model_id,
            reasoning_effort=_routing_effort(request),
            refused_source_ids=frozenset(refused_sources), unsupported_hops=frozenset(unsupported_hops), request=request,
        )
        if only_refusals and failed_reason == "model_unavailable" and not any(not hop.runnable for hop in final_resolution.inspected_hops):
            assert last_upstream_failure is not None
            raise ModelHubError(
                "model_unavailable", status=400,
                turn_outcome=self._produce_model_unavailable_outcome(last_upstream_failure),
            )
        if only_refusals and refused_sources and not any(not hop.runnable for hop in final_resolution.inspected_hops):
            raise ModelHubError(
                "request_refused", status=400,
                turn_outcome=self._produce_refused_terminal_outcome(
                    tuple(refused_sources.values()), last_upstream_failure=last_upstream_failure,
                ),
            )
        # A request that admitted nothing in any walk (another waiter held the
        # half-open slot, or the window closed first) found every hop blocked;
        # it exhausted no attempt of its own.
        attempted = attempted or (recovery_request is not None and recovery_request.attempt_count > 0)
        produce_outcome = (
            self._produce_exhausted_terminal_outcome
            if attempted
            else self._produce_no_candidate_terminal_outcome
        )
        turn_outcome = produce_outcome(
            config=final_config,
            resolution=final_resolution,
            # A Models action must point to the actual supply blocker, not to
            # the still-runnable Source that refused only this request. That
            # refusal's exact HTTP diagnostic remains in attempt provenance.
            last_upstream_failure=None if failed_reason in {"request_refused", "model_unavailable"} else last_upstream_failure,
            quota_cut=self._request_quota_cut(request, recovery_request, final_resolution, quota_cut),
        )
        final_facts = turn_outcome.supply_facts
        if final_facts is None:
            raise AssertionError("exhausted outcome must carry supply facts")
        raise ModelHubError(
            RECOVERY_EXHAUSTED_CODE if window_closed else "mapping_target_unavailable",
            # 503 asks the client to come again. Where only the person can help, the answer with the provider's own
            # words is the last one: a second request would hear of the state alone. A Source that cannot take
            # this one model is left out of the final chain and may still be ready.
            status=(
                400 if refused_sources and final_facts.supply_state == "interrupted"
                else 409 if attempted and not unsupported_hops and final_resolution.needs_person else 503
            ),
            supply_state=final_facts.supply_state,
            data=(
                _recovery_cause(failed_reason or (recovery_request.reason if recovery_request is not None else None))
                if window_closed
                else None
            ),
            blockers=exact_hop_blockers(final_resolution),
            turn_outcome=turn_outcome,
        )

    async def _observe_handle_recovery(
        self, source_id: str, generation: int | None, handle: InvokeHandle,
        *, backend: BackendName, model_id: str, target_model_id: str,
    ) -> bool:
        observed = handle.observed
        proved = observed is not None and observed.model_output_started
        if proved:
            await self._record_recovery_success(
                source_id, generation, backend=backend, model_id=model_id, target_model_id=target_model_id,
            )
        return proved

    async def _fetch_the_first_engine(self) -> None:
        """One attempt after another, for every request that waits, until the engine of a new machine is here."""

        while True:
            changed = self.recovery.changed
            self._first_engine_has_no_room = False
            try:
                return await self._prepare_engine_for_demand()
            except ModelHubError as exc:
                self._first_engine_has_no_room = _is_disk_full_error(exc)
                passes = self._first_engine_has_no_room or (
                    exc.data.get("reason") in {ENGINE_DOWNLOAD_FAILED, ENGINE_INSTALL_ALREADY_RUNNING}
                )
                if not passes or self._runtime_resume_stopped or not self.store.load().enabled:
                    raise
            await self.recovery.wait(ENGINE_MISSING_RETRY_SECONDS, changed)
            if self._runtime_resume_stopped or not self.store.load().enabled:
                raise ModelHubError("engine_down", status=503)

    @contextmanager
    def _says_when_the_engine_is_replaced(self, recovery_request: RecoveryRequest | None) -> Iterator[None]:
        """A request that comes while an engine is taken back waits for the next one, which takes minutes."""

        withdrawn = getattr(self.adapter, "withdrawn", None)
        if recovery_request is None or withdrawn is None:
            yield
            return
        waiting = RecoveryRequest(self.recovery, observer=recovery_request.observer, reason=ENGINE_IS_REPLACED)

        def say() -> None:
            if withdrawn.is_set():
                waiting.start()
                waiting.publish("waiting")

        soon = asyncio.get_running_loop().call_later(ENGINE_SOON_SECONDS, say)
        try:
            yield
        finally:
            soon.cancel()
            if waiting.started is not None:
                waiting.clear()

    async def _wait_for_the_first_engine(self, observer: Callable[[dict | None], None] | None) -> None:
        """On a new machine a request waits for the engine, however long the net is away, and says so.

        The fetching belongs to the service: a Stop ends the waiting at once, and the next request finds it going on.
        """

        fetching = self._first_engine_task
        if fetching is None or fetching.done():
            fetching = self._first_engine_task = asyncio.create_task(
                self._fetch_the_first_engine(), name="model-hub-first-engine",
            )
            fetching.add_done_callback(lambda task: task.cancelled() or task.exception())
        waiting = RecoveryRequest(self.recovery, observer=observer)
        try:
            while not (await asyncio.wait({fetching}, timeout=ENGINE_SOON_SECONDS))[0]:
                if waiting.started is None and (await self.adapter.status()).installed_version is not None:
                    continue
                reason = ENGINE_HAS_NO_ROOM if self._first_engine_has_no_room else ENGINE_MISSING
                if waiting.reason != reason:  # Room on the disk is the one thing only he can make.
                    waiting.reason = reason
                    waiting.start()
                    waiting.publish("waiting")
            await asyncio.shield(fetching)
        finally:
            if waiting.started is not None:
                waiting.clear()

    async def _next_engine_try(self) -> Any:
        ask = getattr(self.adapter, "next_engine_try", None)
        return await ask() if callable(ask) else None

    async def _try_the_engine_again(self) -> None:
        """While somebody waits for an engine that was given up: when its time has come, or a message has just come.

        One whose start Avibe itself did not outlive is never brought forward by a message, or each of them would stop
        everybody's work. Once it was cut off every time, it waits for a moment in which there is none.
        """
        while self._engine_waiters:
            changed = self.recovery.changed
            due = self._engine_next_try = await self._next_engine_try()
            if due is None:
                return  # It runs, perhaps by a person's Retry, or it was taken back.
            if self._runtime_resume_stopped or not self.store.load().enabled:
                raise ModelHubError("engine_down", status=503)
            wait = 0.0 if self._engine_asked and not due.cut_off else due.at - self.now().timestamp()
            if self._engine_tried is not None:
                wait = max(wait, self._engine_tried + ENGINE_TRIES_APART_SECONDS - self.recovery.monotonic())
            if wait <= 0 and due.when_quiet and not self.only_waits_for_the_engine():
                wait = ENGINE_MISSING_RETRY_SECONDS
            if wait > 0:
                await self.recovery.wait(min(wait, ENGINE_MISSING_RETRY_SECONDS), changed)
                continue
            self._engine_tried = self.recovery.monotonic()
            try:
                await self.retry_locked_engine()
                await self._prepare_engine_for_demand(wait_for_resume=False)
                await self._engine_call(self.adapter.start())
            except ModelHubError as exc:
                logger.warning("Model Hub engine did not start when it was tried again: %s", exc.code)
            self._engine_asked = False  # Who came meanwhile shares this try.

    @property
    def had_an_engine(self) -> bool:
        return self._engine_was_ready

    async def has_no_engine(self) -> bool:
        """Whether a request would wait for one: it was given up, or a new machine has none yet."""
        return await self._next_engine_try() is not None or (
            not self._engine_was_ready and (await self.adapter.status()).installed_version is None
        )

    async def wait_for_an_engine(self, observer: Callable[[dict | None], None] | None) -> None:
        """For a message that has not been handed to its program yet."""
        while await self.has_no_engine():
            if await self._next_engine_try() is not None:
                await self._wait_for_an_engine_that_does_not_start(observer)
                continue
            try:
                await self._wait_for_the_first_engine(observer)
            except ModelHubError:
                if await self._next_engine_try() is None:
                    raise

    async def _wait_for_an_engine_that_does_not_start(
        self, observer: Callable[[dict | None], None] | None, *, until: float | None = None,
    ) -> None:
        """As on a new machine: the request stays, says why, and goes on by itself. A Stop ends its waiting at once."""
        waiting = RecoveryRequest(self.recovery, observer=observer, reason=ENGINE_DOES_NOT_START)
        waiting.start()
        self._engine_waiters += 1
        self._engine_asked = True
        said = None
        try:
            trying = self._engine_again_task
            if trying is None or trying.done():
                trying = self._engine_again_task = asyncio.create_task(
                    self._try_the_engine_again(), name="model-hub-engine-again",
                )
                trying.add_done_callback(lambda task: task.cancelled() or task.exception())
            else:
                self.recovery.notify()
            while not (await asyncio.wait({trying}, timeout=ENGINE_SOON_SECONDS))[0]:
                if until is not None and self.recovery.monotonic() >= until:
                    raise ModelHubError("engine_down", status=503)
                if (due := self._engine_next_try) is not None and due != said:
                    said = due
                    waiting.publish("waiting", next_eligible_at=datetime.fromtimestamp(due.at, timezone.utc).isoformat())
            await asyncio.shield(trying)
        finally:
            self._engine_waiters -= 1
            if said is not None:
                waiting.clear()

    def _request_quota_cut(
        self, request: object, pending: RecoveryRequest | None, resolution: ModelHubTurnResolution,
        attempted: QuotaCutEvidence | None,
    ) -> QuotaCutEvidence | None:
        """What the request's own attempt proved, unless the route waits for something else: after a person's question, and
        where its own attempt broke off while another request's refusal put the route to rest for its quota (Claude Code asks
        for a title beside the answer). Where the last one it asked is out of quota and one before it is only away, it waits
        for that one."""

        if pending is None:
            return attempted
        standing = quota_cut_or_none(
            lambda: blocked_quota_cut(resolution, self.recovery),
            context=f"backend={resolution.backend} model={resolution.requested_model}",
        )
        cut = standing if attempted is None or pending.asked or (
            standing is not None and standing.away != attempted.away) else attempted
        return replace(cut, alone=True) if cut is not None and getattr(request, "own_rests", None) else cut

    async def _person_may_ask(self, request: object, hops: tuple[ExactHopInspection, ...]) -> PersonQuestion | None:
        """The resting Source a person's message asks once, before its known reset (docs/plans/quota-auto-continue.md).

        The first one on the route that rests for its quota, and only while its refusal is older than the Turn:
        a program's own retries, and everybody who waited for another chat's question, find a newer one.
        """

        turn: OpeningTurn | None = getattr(request, "opening_turn", None)
        hop = next((
            hop for hop in hops
            if supply_blocker_reason(hop) == "quota_exhausted" and not self._effort_refused(hop.source, hop.model_id, request)
        ), None)
        if turn is None or hop is None or (opened_at := turn.opened_at()) is None:
            return None
        question = PersonQuestion(hop.source_id, hop.model_id, opened_at)
        return question if self.recovery.may_ask(question) and await turn.began_by_person() else None

    async def _refused_alone(
        self, request: object, source_id: str, target: str, *, backend: str, model_id: str,
        decision: ResolutionDecision, outcome: RawCallOutcome,
    ) -> bool:
        """Whether a Source that has answered others since this chat last failed refuses it again: for this request
        alone it then rests, as long as the request may wait, and nobody else notices.

        Only what the provider itself answered. A lost connection rests it for seconds, and is worth another go.
        """

        turn: OpeningTurn | None = getattr(request, "opening_turn", None)
        answered = self._answered_at.get((source_id, target))
        if (turn is None or answered is None or decision.reason not in AWAY_REASONS or outcome.http_status is None
                or outcome.stream_started or quota_notice("", decision, outcome) is not None):
            return False
        failed = await turn.failed_before(backend, model_id)
        if failed is None or answered <= failed:
            return False
        request.own_rests[source_id, target] = SourceRecoveryAnnotation(
            reason=cast(str, decision.reason),
            retry_at=(self.now() + timedelta(seconds=self.recovery.window_seconds)).isoformat(),
        )
        return True

    async def resolve_with_recovery(
        self, *, recovery_observer: Callable[[dict | None], None] | None = None,
        prepare_response: Callable[[ResolvedInvocation], Awaitable[RawCallOutcome | None]] | None = None,
        **kwargs,
    ) -> ResolvedInvocation:
        """One pending model request, including all fallback passes and waits.

        A gateway may buffer and settle a response before committing it. It
        returns only a settled retryable outcome, never an unconsumed handle;
        that replay shares this pending request rather than opening a new window.
        """

        if self.recovery.window_seconds == 0 or getattr(kwargs.get("request"), "plain_thread_recovery", False):
            # Single walk for probes and the caller's one final recovery send.
            return await self.resolve(**kwargs)
        pending = RecoveryRequest(self.recovery, observer=recovery_observer)
        supply_channel = kwargs.get("supply_channel")
        started_again, busy_since = False, None
        until = self.recovery.monotonic() + ENGINE_WAIT_INSIDE_CLAUDE_SECONDS if kwargs.get("backend") == "claude" else None
        try:
            while True:
                pending.sent = False
                try:
                    resolved = await self.resolve(**kwargs, recovery_request=pending)
                    pending.claim = None  # The handle's owner settles it.
                    retry_outcome = await prepare_response(resolved) if prepare_response is not None else None
                    if retry_outcome is None:
                        return resolved
                    if retry_outcome.responses_transport_failure and pending.asking is None:
                        break
                    pending.start()
                    pending.reason = "server_error"
                    pending.quota = None
                    pending.quota_cut = None
                    pending.asking = None
                    pending.last_upstream_failure = self._upstream_failure(
                        resolved.source_label, retry_outcome, source_id=resolved.source_id,
                        model_id=resolved.model_id, inventory_member=resolved.inventory_member,
                    )
                    if getattr(kwargs.get("request"), "pinned_hop", None) is not None:
                        # Never replay opaque continuation content on a different
                        # hop. Its caller owns re-rendering the portable request.
                        raise _pin_unavailable()
                except ModelHubError as exc:
                    asking, pending.asking = pending.asking, None
                    if asking is not None and exc.code in {"engine_down", "upstream_protocol_error"}:
                        if pending.claim is not None:
                            self.recovery.release(*pending.claim)
                            pending.claim = None
                        # Without the question this request would have met only the wait it asked about, so it still
                        # does. Nothing is sent again: the call may have run. If that wait has ended or changed
                        # meanwhile, the fault is shown as it is.
                        unavailable = await self._read_unavailable_native_sources(self.store.load(), kwargs["backend"])
                        if self.recovery.may_ask(asking):
                            raise self._question_lost(asking, pending, unavailable, **kwargs) from exc
                    if exc.code == "engine_down" and not pending.sent:
                        if await self._next_engine_try() is not None:
                            await self._wait_for_an_engine_that_does_not_start(recovery_observer, until=until)
                            pending.started = busy_since = None  # No provider was waited for meanwhile.
                            continue
                        if exc.data.get("reason") == ENGINE_INSTALL_ALREADY_RUNNING:
                            # Busy is not down: another request starts it at this moment, or an update puts a new one in place.
                            busy_since = self.recovery.monotonic() if busy_since is None else busy_since
                            if self.recovery.monotonic() - busy_since < ENGINE_BUSY_SECONDS:
                                await self.recovery.wait(1.0, self.recovery.changed)
                                continue
                            raise
                        # It may have worked until now. The second failure decides, before he hears of one.
                        if not started_again and not pending.expired:
                            started_again = True
                            continue
                    projection = exc.turn_outcome
                    if (
                        projection is None or projection.outcome not in {"no_candidate", "exhausted"}
                        or projection.supply_facts is None
                        or (pending.non_retryable_failure and not pending.owed_hops)
                    ):
                        raise
                    pending.start()
                    if pending.expired:
                        raise self._recovery_exhausted(exc, pending) from exc
                    config = self.store.load()
                    request = kwargs.get("request")
                    unavailable = await self._read_unavailable_native_sources(config, kwargs["backend"], required=supply_channel is None)
                    resolution = self._invocation_resolution(
                        config, kwargs["backend"], kwargs["model_id"], supply_channel, request=request,
                        unavailable_source_ids=unavailable,
                    )
                    if any(
                        hop.source is not None
                        and hop.model_id is not None
                        and (hop.source_id, hop.model_id) not in pending.unoffered_hops
                        and (not pending.owed_hops or (hop.source_id, hop.model_id) in pending.owed_hops)
                        and not self._effort_refused(hop.source, hop.model_id, request)
                        for hop in resolution.candidate_hops
                    ):
                        # Retry now only for a hop this request may use: a hop
                        # that refuses its effort would spin the loop.
                        continue
                    # An action already owed elsewhere in the chain keeps it
                    # `interrupted` for display, but must not end this request
                    # while another hop may still heal.
                    waitable = tuple(
                        hop for hop in resolution.self_healing_hops(supply_channel)
                        if (hop.source_id, hop.model_id) not in pending.unoffered_hops
                    )
                    if pending.owed_hops:
                        waitable = tuple(h for h in waitable if (h.source_id, h.model_id) in pending.owed_hops)
                    if not waitable:
                        raise
                    annotations = self.recovery.annotations(config)
                    waits = [
                        (
                            max(0.0, (parse_model_hub_timestamp(hop.retry_at) - self.now()).total_seconds()),
                            hop,
                        )
                        for hop in waitable
                        if hop.recovery != "in_flight" and hop.retry_at
                        and not self.recovery.rests_briefly(hop.source_id, hop.model_id)
                    ]
                    selected = min(waits, key=lambda item: item[0]) if waits else None
                    delay = selected[0] if selected is not None else pending.remaining
                    hop = selected[1] if selected is not None else waitable[0]
                    pending.source_id = hop.source_id
                    annotation = annotations.get((hop.source_id, hop.model_id))
                    pending.reason = annotation.reason if annotation else pending.reason
                    pending.quota = self.recovery.waiting_quota(hop.source, hop.model_id)
                    if delay >= pending.remaining - RECOVERY_ADMISSION_MARGIN_SECONDS:
                        # Another admitted owner can still wake this request early.
                        if not any(hop.recovery == "in_flight" for hop in waitable):
                            # Asked in the walk that just ended: that was the one question.
                            if asking is None and (question := await self._person_may_ask(request, waitable)):
                                pending.asking, pending.asked = question, True
                                if (stream_wait := getattr(request, "vibey_stream", None)) is not None:
                                    stream_wait.patient = True  # One question, never cut short and sent again.
                                continue
                            raise self._recovery_exhausted(exc, pending) from exc
                        delay = pending.remaining
                    changed = self.recovery.changed
                    pending.publish("waiting", next_eligible_at=hop.retry_at)
                    await self.recovery.wait(delay, changed)
                    if pending.expired:
                        # Preserve this request's admission-expiry cause even
                        # if an owner succeeded or configuration changed on wake.
                        raise self._recovery_exhausted(exc, pending) from exc
            # Outside the recovery walk: this one exact re-admission must never
            # turn into a wait, failover, or third send if the replacement fails.
            pending.resending = True
            stream_wait = getattr(kwargs.get('request'), 'vibey_stream', None)
            if stream_wait is not None:
                stream_wait.patient = True  # the exact replay has no further retry
            try:
                replayed = await self.resolve(**kwargs, recovery_request=pending, exact_replay=resolved)
                pending.claim = None
                return replayed
            except _InvocationPlanChanged:
                raise ModelHubError(
                    "stream_interrupted", status=502,
                    turn_outcome=self._produce_attempt_terminal_outcome(
                        unavailable_source_ids=await self._read_unavailable_native_sources(self.store.load(), resolved.backend),
                        backend=resolved.backend, model_id=resolved.requested_model_id,
                        source_id=resolved.source_id, source_model_id=resolved.model_id,
                        reasoning_effort=resolved.routing_effort,
                        source_transition_persisted=False,  # no replacement was admitted
                        outcome=retry_outcome, decision=ResolutionDecision(
                            "surface", reason="unclassified_error", error_code="stream_interrupted",
                        ),
                    ),
                ) from None
        finally:
            if pending.claim is not None:
                self.recovery.release(*pending.claim)
            pending.clear()

    def _question_lost(
        self, asking: PersonQuestion, pending: RecoveryRequest, unavailable: frozenset[str], *,
        backend: BackendName, model_id: str,
        request: Mapping[str, Any], **_kwargs: object,
    ) -> ModelHubError:
        config, resolution = self._inspect_terminal_chain(
            backend=backend, model_id=model_id, reasoning_effort=_routing_effort(request),
            unavailable_source_ids=unavailable,
        )
        pending.reason = "quota_exhausted"
        pending.quota = self.recovery.waiting_quota(self._source(config, asking.source_id), asking.model_id)
        outcome = self._produce_no_candidate_terminal_outcome(config=config, resolution=resolution)
        return self._recovery_exhausted(ModelHubError(
            "mapping_target_unavailable", status=409, turn_outcome=outcome, blockers=exact_hop_blockers(resolution),
            supply_state=outcome.supply_facts.supply_state if outcome.supply_facts is not None else None,
        ), pending)

    def _recovery_exhausted(self, error: ModelHubError, pending: RecoveryRequest) -> ModelHubError:
        # The walk's own failure is the most recent one; otherwise the reason the request was waiting out.
        data = error.data if error.code == RECOVERY_EXHAUSTED_CODE and error.data else _recovery_cause(pending.reason)
        projection = error.turn_outcome
        quota = pending.quota
        if quota is not None and projection is not None:
            # A quota wait must not mask a stronger blocker that needs action.
            # Keep the attempts in provenance, not provider prose in the notice.
            if projection.supply_facts is not None and projection.supply_facts.supply_state == "waiting":
                if quota.reset_at is not None and quota.reset_at <= self.now():
                    quota = replace(quota, reset_at=None)
                projection = replace(projection, quota_notice=quota)
            else:
                projection = replace(projection, last_upstream_failure=None)
        return ModelHubError(
            RECOVERY_EXHAUSTED_CODE, status=error.status,
            supply_state=error.supply_state, blockers=error.blockers,
            data=data, turn_outcome=projection,
        )


def _recovery_cause(reason: str | None) -> dict[str, str] | None:
    """The failure an exhausted recovery waited out, for the caller to classify (``classification.py`` reasons)."""

    return {"cause": reason} if reason else None


def _project_root(folder: str) -> Path:
    """Where a project really lies. One that does not answer keeps the name it has, and its files count as unreadable."""
    root = Path(folder).expanduser().absolute()
    try:
        return read_folder_sync(root, root.resolve)
    except OSError:
        return root


def create_default_service(
    *,
    adapter: Optional[EngineAdapter] = None,
    native_oauth_adapter: Optional[NativeOAuthAdapter] = None,
    requested_model_override: Optional[Callable[[BackendName], Optional[str]]] = None,
    selected_agent_override: Optional[Callable[[BackendName], Optional[str]]] = None,
    named_agents_override: Optional[
        Callable[[BackendName], list[tuple[str, Optional[str]]]]
    ] = None,
    builtin_agent_models_override: Optional[
        Callable[[], list[tuple[BackendName, str]]]
    ] = None,
    cli_present_override: Optional[Callable[[BackendName], bool]] = None,
    backend_enabled_override: Optional[Callable[[BackendName], bool]] = None,
    cli_presence_refresh: Optional[
        Callable[[bool, tuple[BackendName, ...] | None], None]
    ] = None,
    backend_catalog_changed: Optional[
        Callable[[BackendName], Awaitable[None]]
    ] = None,
    repair_model_selections: Optional[
        Callable[[frozenset[str]], Awaitable[int]]
    ] = None,
    rename_model_selections: Optional[Callable[[Mapping[str, str]], Awaitable[int]]] = None,
) -> ModelHubService:
    if adapter is None:
        from vibe.model_hub_runtime import get_model_hub_engine_adapter

        adapter = get_model_hub_engine_adapter()

    if native_oauth_adapter is None:
        from .native_oauth import create_native_oauth_adapter

        native_oauth_adapter = create_native_oauth_adapter()

    def local_projects() -> list[dict]:
        if not paths.get_sqlite_state_path().exists():
            return []
        from storage.db import get_cached_sqlite_engine
        from storage.projects_service import list_projects
        from vibe.authorization import instance_owner_context

        with get_cached_sqlite_engine().connect() as connection:
            projects = list_projects(
                connection, include_archived=True,
                authorization_context=instance_owner_context(),
            )
        return [project for project in projects if project.get("folder_path")]

    def migration_project_names(roots: Collection[Path]) -> list[str]:
        """As the person named them. A silent folder keeps the path it is registered with (``_project_root``)."""
        if not roots:
            return []
        named = {Path(project["folder_path"]).expanduser().absolute(): project["display_name"] for project in local_projects()}
        return [named.get(root) or root.name or str(root) for root in roots]

    def migration_project_roots() -> tuple[Path, ...]:
        # This owner-only operation covers registered local projects and the
        # default workdir, never an unbounded home/filesystem walk.
        folders: set[str] = set()
        try:
            config = V2Config.load()
        except FileNotFoundError:
            pass
        else:
            if config.runtime.default_cwd:
                folders.add(config.runtime.default_cwd)
        folders.update(project["folder_path"] for project in local_projects())
        return tuple(sorted(set(side_by_side(_project_root, folders))))

    return ModelHubService(
        store=V2ModelHubConfigStore(),
        adapter=adapter,
        events=BoundedEventLog(paths.get_state_dir() / "model_hub_resolution_events.json"),
        provenance=BoundedProvenanceStore(
            paths.get_state_dir() / "model_hub_turn_provenance.json",
            coalesce_seconds=PROVENANCE_WRITE_COALESCE_SECONDS,
        ),
        usage=BoundedUsageLedger(paths.get_state_dir() / "model_hub_usage.json"),
        native_oauth_adapter=native_oauth_adapter,
        oauth_flows=OAuthFlowRegistry(paths.get_state_dir() / "model_hub_oauth_flows.json"),
        revocations=CredentialRevocationJournal(paths.get_state_dir() / "model_hub_pending_revocations.json"),
        migration_project_roots=migration_project_roots,
        migration_project_names=migration_project_names,
        requested_model_override=requested_model_override,
        selected_agent_override=selected_agent_override,
        named_agents_override=named_agents_override,
        builtin_agent_models_override=builtin_agent_models_override,
        cli_present_override=cli_present_override,
        backend_enabled_override=backend_enabled_override,
        cli_presence_refresh=cli_presence_refresh,
        backend_catalog_changed=backend_catalog_changed,
        repair_model_selections=repair_model_selections,
        rename_model_selections=rename_model_selections,
    )
