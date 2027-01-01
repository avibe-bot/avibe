from __future__ import annotations

import asyncio
import copy
import json
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping
from unittest.mock import patch

import pytest

from config.v2_config import (
    MODEL_HUB_BACKENDS,
    ModelHubAgentSupplyConfig,
    ModelHubBackendModelConfig,
    ModelHubConfig,
    ModelHubMenuConfig,
    ModelHubModelConfig,
    ModelHubRouteConfig,
    ModelHubRouteHopConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
)
from core.handlers.model_hub.adapter import (
    ApiKeyModelsCheck,
    DiscoveredModel,
    EngineEnsureResult,
    EngineHealth,
    EngineStatus,
    ObservationDiscovery,
    ObservationOutcome,
    RawCallOutcome,
    RawOutcomeKind,
    SourceObservation,
)
from core.handlers.model_hub.async_owner import await_owned_task
from core.handlers.model_hub.classification import (
    SOURCE_SETTLEMENT_AUTHORITY,
    classify_outcome,
    source_settlement_allowed,
    terminal_outcome_category,
)
from core.handlers.model_hub.events import (
    BoundedEventLog,
)
from core.handlers.model_hub.errors import ModelDiscoveryError
from core.handlers.model_hub.provenance import (
    TurnSupplyBlocker,
    produce_turn_outcome,
    project_turn_outcome_copy,
    render_turn_outcome_copy,
)
from core.handlers.model_hub.request import ModelHubRequest
from core.handlers.model_hub.resolver import (
    allowed_origins,
    inspect_exact_hop,
    resolve_model_hub_turn,
)
from core.handlers.model_hub.revocations import CredentialRevocationJournal
from core.handlers.model_hub.service import (
    ModelHubError,
    ModelHubService,
    _matching_v1_model_id,
)


E64_SETTLEMENT_BOUNDARIES = json.loads(
    (
        Path(__file__).parent
        / "fixtures/model_hub/e64_settlement_boundaries.json"
    ).read_text(encoding="utf-8")
)


class MemoryStore:
    def __init__(self, config: ModelHubConfig):
        self.config = config
        self.requested_models = {"claude": "claude-opus-4-6"}
        self.recovery = False

    def load(self) -> ModelHubConfig:
        return self.config

    def save(self, config: ModelHubConfig) -> None:
        if self.recovery:
            raise ValueError(
                "Config was loaded with recovery warnings; repair the backed-up config before saving changes"
            )
        self.config = config

    def requested_model(self, backend: str) -> str:
        return self.requested_models.get(backend, "")

    def mutate(self, mutator):
        config = copy.deepcopy(self.config)
        if mutator(config):
            self.save(config)


def test_source_settlement_authority_never_downgrades_a_decided_error() -> None:
    assert source_settlement_allowed("error", "network") is False
    assert source_settlement_allowed("cooldown", "unclassified_error") is True


def test_source_settlement_authority_is_transitive() -> None:
    representatives = {
        rule.status: reason
        for reason, rule in SOURCE_SETTLEMENT_AUTHORITY.items()
    }
    assert set(representatives) == {"cooldown", "error", "needs_action"}
    assert len({rule.priority for rule in SOURCE_SETTLEMENT_AUTHORITY.values()}) == len(
        representatives
    )
    for existing_status in ("active", "standby", *representatives):
        for middle_status, middle_reason in representatives.items():
            for final_reason in representatives.values():
                if source_settlement_allowed(
                    existing_status, middle_reason
                ) and source_settlement_allowed(middle_status, final_reason):
                    assert source_settlement_allowed(existing_status, final_reason)


@pytest.mark.parametrize(
    "fixture",
    E64_SETTLEMENT_BOUNDARIES["stream_errors"],
    ids=lambda fixture: fixture["code"],
)
def test_streamed_native_transient_errors_keep_their_settlement_class(
    fixture: dict[str, object],
) -> None:
    decision = classify_outcome(
        RawCallOutcome(
            kind=RawOutcomeKind.HTTP_ERROR,
            http_status=200,
            error_code=str(fixture["code"]),
            redacted_message=None,
            stream_started=True,
            model_id="upstream-model",
            source_id="src_streamerr01",
        )
    )

    assert decision.action == "surface"
    assert decision.reason == fixture["reason"]
    assert decision.cooldown_seconds == fixture["cooldown_seconds"]
    assert decision.error_code == "stream_interrupted"


class FakeInvokeHandle:
    def __init__(self, outcome: RawCallOutcome):
        self._outcome = outcome
        self.stream = None

    @property
    def observed(self):
        return None

    async def outcome(self) -> RawCallOutcome:
        return self._outcome

    async def close_stream(self) -> None:
        return None


class FakeAdapter:
    def __init__(self, discovered: tuple[str, ...] = ("claude-opus-4-6",)):
        self.discovered = discovered
        self.observation: SourceObservation | None = None
        self.observation_error: BaseException | None = None
        self.discovery_error: BaseException | None = None
        self.observed_protocol_orders: list[tuple[str, ...]] = []
        self.revoked: list[str] = []
        self.revoke_error = False
        self.revoke_started: asyncio.Event | None = None
        self.revoke_block: asyncio.Event | None = None
        self.provisioned: list[str] = []
        self.retargeted: list[tuple[str, str | None, str]] = []
        self.synced: list[tuple] = []
        self.discovery_started: asyncio.Event | None = None
        self.discovery_block: asyncio.Event | None = None
        self.provision_started: asyncio.Event | None = None
        self.provision_block: asyncio.Event | None = None
        self.sync_started: asyncio.Event | None = None
        self.sync_block: asyncio.Event | None = None
        self.outcomes = deque()
        self.invocations: list[tuple[str, str]] = []
        self.invocation_requests: list[Mapping[str, object]] = []
        self.refreshable_credential_refs: set[str] = set()
        self.capability_queries: list[str] = []

    async def ensure_installed(self, *, force=False, offline=False):
        return EngineEnsureResult(status=await self.status(), changed=force)

    async def start(self):
        return await self.status()

    async def stop(self):
        return None

    async def status(self):
        return EngineStatus(EngineHealth.OK, "test", True, "127.0.0.1", 15220, None)

    async def gateway_token(self):
        return "local-test-token"

    async def credential_auth_scheme(self, credential_ref):
        return None

    async def provision_credential(self, vendor, protocol, secret, base_url):
        self.provisioned.append(secret)
        return f"cred_{len(self.provisioned):08d}"

    async def provision_transient_credential(self, vendor, secret, base_url):
        self.provisioned.append(secret)
        if self.provision_started is not None:
            self.provision_started.set()
        if self.provision_block is not None:
            await self.provision_block.wait()
        return f"cred_{len(self.provisioned):08d}"

    async def retarget_api_key_credential(
        self,
        credential_ref,
        vendor,
        protocol,
        base_url,
    ):
        replacement_ref = f"cred_retarget{len(self.retargeted) + 1:04d}"
        self.retargeted.append((credential_ref, base_url, replacement_ref))
        return replacement_ref

    async def revoke_credential(self, credential_ref):
        if self.revoke_error:
            raise RuntimeError("injected revoke failure")
        if self.revoke_started is not None:
            self.revoke_started.set()
        if self.revoke_block is not None:
            await self.revoke_block.wait()
        self.revoked.append(credential_ref)

    async def revoke_api_key_credential(self, credential_ref):
        await self.revoke_credential(credential_ref)

    async def credential_supports_refresh(self, credential_ref):
        self.capability_queries.append(credential_ref)
        return credential_ref in self.refreshable_credential_refs

    async def sync_sources(self, bindings):
        self.synced.append(tuple(bindings))
        if self.sync_started is not None:
            self.sync_started.set()
        if self.sync_block is not None:
            await self.sync_block.wait()

    async def discover_models(self, vendor, protocol, base_url, credential_ref, *, start_engine=True):
        if self.discovery_started is not None:
            self.discovery_started.set()
        if self.discovery_block is not None:
            await self.discovery_block.wait()
        if self.discovery_error is not None:
            raise self.discovery_error
        return tuple(DiscoveredModel(id=model_id) for model_id in self.discovered)

    async def check_api_key_models(
        self, vendor, protocol, base_url, *, secret=None, credential_ref=None, timeout,
    ):
        try:
            models = await asyncio.wait_for(
                self.discover_models(vendor, protocol, base_url, credential_ref), timeout=timeout,
            )
        except ModelDiscoveryError as exc:
            return ApiKeyModelsCheck(authenticated=False if exc.rejected_status is not None else None)
        except asyncio.TimeoutError:
            return ApiKeyModelsCheck(authenticated=None)
        return ApiKeyModelsCheck(authenticated=None, models=tuple(models))

    async def observe_source(self, vendor, base_url, credential_ref, protocol_order):
        self.observed_protocol_orders.append(tuple(protocol_order))
        if self.discovery_started is not None:
            self.discovery_started.set()
        if self.discovery_block is not None:
            await self.discovery_block.wait()
        if self.observation_error is not None:
            raise self.observation_error
        return self.observation or SourceObservation(
            outcome=ObservationOutcome.OBSERVED,
            reachable=True,
            authenticated=True,
            protocol=protocol_order[0],
            discovery=ObservationDiscovery.SUCCEEDED,
            models=tuple(DiscoveredModel(id=model_id) for model_id in self.discovered),
        )

    async def invoke(self, source_id, model_id, request, stream, origin, *, on_admitted=None):
        if on_admitted is not None:
            on_admitted()
        self.invocations.append((source_id, model_id))
        self.invocation_requests.append(request)
        outcome = self.outcomes.popleft()
        return FakeInvokeHandle(outcome)


def _source(
    source_id: str,
    model_ids: tuple[str, ...] = ("claude-opus-4-6",),
    *,
    kind: str = "api_key",
    vendor: str = "anthropic",
    channel: str = "hub",
    status: str = "standby",
    credential_ref: str | None = "cred_source",
) -> ModelHubSourceConfig:
    return ModelHubSourceConfig(
        id=source_id,
        kind=kind,
        vendor=vendor,
        display_name=source_id,
        protocol="anthropic" if vendor == "anthropic" else "openai_responses",
        supply_channel=channel,
        billing="monthly" if kind == "subscription" else "metered",
        state=ModelHubSourceStateConfig(status=status),
        models=[ModelHubModelConfig(id=item, provenance="discovered") for item in model_ids],
        credential_ref=credential_ref,
    )


def _config(sources: list[ModelHubSourceConfig], *, model: str = "claude-opus-4-6") -> ModelHubConfig:
    agents = {
        backend: ModelHubAgentSupplyConfig.default(backend, mode="hub")
        for backend in ("claude", "codex", "opencode")
    }
    for backend, agent in agents.items():
        # Historical empty seeds now inherit the backend defaults.
        agent.routes = {entry.id: ModelHubRouteConfig() for entry in agent.models}
        eligible = [source.id for source in sources if ModelHubConfig.source_eligible_for_backend(source, backend)]
        agent.sources.order = eligible
    agents["claude"].routes[model] = ModelHubRouteConfig(
        hops=tuple(ModelHubRouteHopConfig(source.id, model) for source in sources)
    )
    return ModelHubConfig(sources=sources, agents=agents)


@asynccontextmanager
async def _idle_mode_guard(backends, *, external_processes=True):
    # A mode switch retires the runtime under the migration guard; these
    # fixtures have no running work for it to interrupt.
    async def verify_idle():
        pass
    yield verify_idle


def _service(tmp_path: Path, config: ModelHubConfig, adapter: FakeAdapter | None = None) -> tuple[ModelHubService, MemoryStore, FakeAdapter]:
    store = MemoryStore(config)
    adapter = adapter or FakeAdapter()
    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        now=lambda: datetime(2026, 8, 9, tzinfo=timezone.utc),
        requested_model_override=store.requested_model,
    )
    return service, store, adapter


def test_matching_v1_claude_aliases_persist_concrete_observed_id():
    source = _source(
        "src_claudev1",
        (
            "opus",
            "claude-opus-4-6",
            "claude-opus-4-5-20251101",
            "claude-opus-4-6-20260101",
            "claude-opus-4-6-20260115",
        ),
        kind="subscription",
        channel="native_cli",
        credential_ref=None,
    )
    assert _matching_v1_model_id(backend="claude", requested_model="claude-opus-4-6", source=source) == "claude-opus-4-6-20260115"
    assert _matching_v1_model_id(backend="claude", requested_model="opus", source=source) == "claude-opus-4-6-20260115"
    assert _matching_v1_model_id(backend="claude", requested_model="claude-opus-4-6-20260101", source=source) == "claude-opus-4-6-20260101"
    assert _matching_v1_model_id(backend="claude", requested_model="claude-opus-4-6-20250101", source=source) is None


def test_matching_v1_fable_alias_uses_observed_family_but_pinned_version_never_downgrades():
    source = _source(
        "src_fable01", ("fable", "claude-fable-5", "claude-fable-5-1", "claude-fable-5-2"),
        kind="subscription", channel="native_cli", credential_ref=None,
    )
    assert _matching_v1_model_id(backend="claude", requested_model="fable", source=source) == "claude-fable-5-2"
    assert _matching_v1_model_id(backend="claude", requested_model="claude-fable-5-1", source=source) == "claude-fable-5-1"
    source.models = [model for model in source.models if model.id != "claude-fable-5-2"]
    assert _matching_v1_model_id(backend="claude", requested_model="fable", source=source) == "claude-fable-5-1"
    assert _matching_v1_model_id(backend="claude", requested_model="claude-fable-5-2", source=source) is None


@pytest.mark.parametrize(
    ("backend", "model", "vendor"),
    [("claude", "claude-fable-5-2", "anthropic"), ("vibey", "claude-fable-5-2", "anthropic"),
     ("codex", "gpt-6.1-terra", "openai"), ("opencode", "gpt-6.1-terra", "openai"),
     ("vibey", "gpt-6.1-terra", "openai")],
)
def test_new_api_models_resolve_only_the_exact_observed_id(backend, model, vendor):
    source = _source("src_exactnew", (model,), vendor=vendor)
    assert _matching_v1_model_id(backend=backend, requested_model=model, source=source) == model
    assert _matching_v1_model_id(backend=backend, requested_model=f"{vendor}/{model}", source=source) is None
    # Only the Claude CLI rewrites a family alias, so only its routes resolve one.
    assert _matching_v1_model_id(backend=backend, requested_model="fable", source=source) == (
        model if backend == "claude" else None
    )


_HUB_FAMILY_INVENTORY = (
    "sonnet",
    "claude-sonnet-5",
    "claude-sonnet-5-5",
    "claude-sonnet-4-6-20260115",
    "claude-opus-5-5",
    "claude-opus-4-8-20260301",
    "claude-haiku-5-5",
    "claude-fable-5-2",
)


@pytest.mark.parametrize(
    ("requested", "matched"),
    [
        ("sonnet", "claude-sonnet-5-5"),
        ("sonnet[1m]", "claude-sonnet-5-5"),
        ("opus", "claude-opus-5-5"),
        ("opus[1m]", "claude-opus-5-5"),
        ("haiku", "claude-haiku-5-5"),
        ("fable", "claude-fable-5-2"),
        # Everything else keeps literal identity: a pinned id never widens to
        # another member of its family, and a suffix makes no new alias.
        ("claude-sonnet-5", "claude-sonnet-5"),
        ("claude-sonnet-4-6", None),
        ("claude-opus-4-8", None),
        ("claude-opus-5", None),
        ("haiku[1m]", None),
        ("claude-sonnet-5-5[1m]", None),
        ("Sonnet", None),
    ],
)
@pytest.mark.parametrize(("kind", "vendor"), [("api_key", "anthropic"), ("api_key", "custom"), ("subscription", "anthropic")])
def test_claude_alias_selects_the_newest_observed_family_member_on_a_hub_source(kind, vendor, requested, matched):
    """MH-MATCH-003: the Claude CLI sends a concrete id for an alias, so a Hub route must target one."""

    source = _source("src_aliashub", _HUB_FAMILY_INVENTORY, kind=kind, vendor=vendor)

    assert _matching_v1_model_id(backend="claude", requested_model=requested, source=source) == matched
    for backend in ("codex", "opencode", "vibey"):
        assert _matching_v1_model_id(backend=backend, requested_model=requested, source=source) == (
            requested if requested in _HUB_FAMILY_INVENTORY else None
        )


def test_claude_alias_without_an_observed_family_member_keeps_literal_identity():
    listed = _source("src_aliaslit", ("sonnet", "claude-opus-4-6", "anthropic/claude-sonnet-5-5"))

    assert _matching_v1_model_id(backend="claude", requested_model="sonnet", source=listed) == "sonnet"
    assert _matching_v1_model_id(backend="claude", requested_model="haiku", source=listed) is None
    config = _config([listed], model="claude-opus-4-6")
    unmatched = resolve_model_hub_turn(config, "claude", "haiku")
    assert (unmatched.route_origin, unmatched.source_model_ids) == (None, ())


def test_claude_alias_inherits_its_full_ids_route_and_yields_to_an_explicit_one():
    """MH-MATCH-003: an alias and the id it stands for reach the same hop; a saved Route still wins."""

    newest = _source("src_aliasnew", ("claude-sonnet-5", "claude-sonnet-5-5"))
    lagging = _source("src_aliasold", ("claude-sonnet-5",))
    config = _config([newest, lagging], model="claude-opus-4-6")
    config.agents["claude"].routes = {}

    full = resolve_model_hub_turn(config, "claude", "claude-sonnet-5-5")
    assert (full.route_origin, full.source_model_ids) == ("automatic", ((newest.id, "claude-sonnet-5-5"),))
    for alias in ("sonnet", "sonnet[1m]"):
        inherited = resolve_model_hub_turn(config, "claude", alias)
        assert inherited.route_origin == "automatic"
        assert inherited.target_model == full.target_model
        # Each Source answers with its own newest member, as a native Source does.
        assert inherited.source_model_ids == (*full.source_model_ids, (lagging.id, "claude-sonnet-5"))

    config.agents["claude"].routes["sonnet"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(lagging.id, "claude-sonnet-5"),)
    )
    explicit = resolve_model_hub_turn(config, "claude", "sonnet")
    assert (explicit.route_origin, explicit.source_model_ids) == ("manual", ((lagging.id, "claude-sonnet-5"),))
    assert resolve_model_hub_turn(config, "claude", "claude-sonnet-5-5").source_model_ids == full.source_model_ids


def test_matching_v1_is_literal_for_non_native_and_codex():
    source = _source("src_literal1", ("claude-opus-4-6-20260115",), vendor="anthropic")
    assert _matching_v1_model_id(backend="claude", requested_model="claude-opus-4-6", source=source) is None
    assert _matching_v1_model_id(backend="codex", requested_model="claude-opus-4-6", source=source) is None
    assert _matching_v1_model_id(backend="claude", requested_model="claude-opus-4-6-20260115", source=source) == "claude-opus-4-6-20260115"


def test_matching_v1_opencode_uses_the_same_literal_identity_as_codex():
    source = _source("src_openv001", ("x",), vendor="custom")
    assert _matching_v1_model_id(backend="opencode", requested_model="x", source=source) == "x"
    assert _matching_v1_model_id(backend="opencode", requested_model="custom/x", source=source) is None


def test_matching_v1_never_routes_to_manual_inventory():
    source = _source("src_manual001", ("observed",), vendor="custom")
    source.models.append(ModelHubModelConfig(id="manual-target", provenance="manual"))

    assert (
        _matching_v1_model_id(
            backend="codex",
            requested_model="manual-target",
            source=source,
        )
        is None
    )
    assert (
        _matching_v1_model_id(
            backend="opencode",
            requested_model="manual-target",
            source=source,
        )
        is None
    )


def test_runtime_opencode_resolution_never_repeats_bare_name_matching():
    source = _source("src_openv001", ("x",), vendor="custom")
    config = _config([source], model="x")
    agent = config.agents["opencode"]
    agent.menu = ModelHubMenuConfig(view="featured", checked=["x"])
    agent.models = [ModelHubBackendModelConfig(id="x", native_protocol="openai_responses")]
    agent.routes["x"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "x"),)
    )

    exact = resolve_model_hub_turn(config, "opencode", "x")
    prefixed = resolve_model_hub_turn(config, "opencode", "custom/x")

    assert exact.source is source
    assert exact.target_model == "x"
    assert prefixed.source is None


def test_runtime_opencode_resolution_preserves_absent_selection():
    source = _source("src_openv002", ("x",), vendor="custom")
    config = _config([source], model="x")
    agent = config.agents["opencode"]
    agent.menu = ModelHubMenuConfig(view="featured", checked=["x"])
    agent.models = [ModelHubBackendModelConfig(id="x", native_protocol="openai_responses")]
    agent.routes["x"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "x"),)
    )

    resolution = resolve_model_hub_turn(config, "opencode", "")

    assert resolution.requested_model == ""
    assert resolution.source is None


def test_hub_subscription_is_cross_backend_eligible_and_origin_unrestricted():
    source = _source(
        "src_hubsub002",
        ("shared-model",),
        kind="subscription",
        vendor="anthropic",
        channel="hub",
    )
    config = _config([source], model="shared-model")
    config.agents["codex"].routes["shared-model"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "shared-model"),)
    )
    config.agents["codex"].sources.order = [source.id]

    assert all(ModelHubConfig.source_eligible_for_backend(source, backend) for backend in MODEL_HUB_BACKENDS)
    assert allowed_origins(source) == ("vibey", "opencode", "claude", "codex")
    resolution = resolve_model_hub_turn(config, "codex", "shared-model")
    assert resolution.source is source


def test_runtime_resolution_walks_persisted_route_order_only():
    first = _source("src_route001", ("requested",))
    second = _source("src_route002", ("requested",))
    config = _config([first, second], model="requested")
    config.agents["claude"].sources.order = [second.id, first.id]
    resolution = resolve_model_hub_turn(config, "claude", "requested")
    assert resolution.source is first
    assert resolution.target_model == "requested"
    assert [source.id for source in resolution.matching_sources] == [first.id, second.id]


def test_runtime_fallback_uses_selected_hops_exact_model_id():
    first = _source("src_route004", ("upstream-first",))
    second = _source("src_route005", ("upstream-second",))
    config = _config([first, second], model="requested")
    config.agents["claude"].routes["requested"] = ModelHubRouteConfig(
        hops=(
            ModelHubRouteHopConfig(first.id, "upstream-first"),
            ModelHubRouteHopConfig(second.id, "upstream-second"),
        )
    )

    resolution = resolve_model_hub_turn(
        config,
        "claude",
        "requested",
        unavailable_source_ids=frozenset({first.id}),
    )

    assert resolution.source is second
    assert resolution.target_model == "upstream-second"
    assert resolution.supply_status == "degraded"


def test_claude_hub_route_preserves_bare_xai_model_id():
    source = _source("src_xai0001", ("grok-4.7",), vendor="xai")
    config = _config([source], model="grok-4.7")
    config.agents["claude"].routes["grok-4.7"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "grok-4.7"),)
    )

    resolution = resolve_model_hub_turn(config, "claude", "grok-4.7")

    assert resolution.source is source
    assert resolution.target_model == "grok-4.7"


def test_claude_hub_invocation_sends_bare_xai_model_id(tmp_path):
    source = _source("src_xai0002", ("grok-4.7",), vendor="xai")
    config = _config([source], model="grok-4.7")
    config.agents["claude"].routes["grok-4.7"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "grok-4.7"),)
    )
    adapter = FakeAdapter()
    adapter.outcomes.append(
        RawCallOutcome(
            kind=RawOutcomeKind.SUCCESS,
            http_status=200,
            error_code=None,
            redacted_message=None,
            stream_started=False,
            model_id="grok-4.7",
            source_id=source.id,
        )
    )
    service, _store, _ = _service(tmp_path, config, adapter)

    resolved = asyncio.run(
        service.resolve(
            backend="claude",
            model_id="grok-4.7",
            request=ModelHubRequest({}, protocol="anthropic"),
        )
    )

    assert resolved.source_id == source.id
    assert adapter.invocations == [(source.id, "grok-4.7")]


def test_supply_is_degraded_when_a_later_exact_hop_is_blocked():
    first = _source("src_route020", ("requested",))
    second = _source("src_route021", ("requested",), status="cooldown")
    second.state = ModelHubSourceStateConfig(
        status="cooldown",
        retry_at="2099-01-01T00:00:00Z",
        detail_key="models.source.cooldown.rate_limited",
    )
    config = _config([first, second], model="requested")

    resolution = resolve_model_hub_turn(config, "claude", "requested")

    assert resolution.source is first
    assert resolution.supply_status == "degraded"


def test_streamed_protocol_failure_preserves_its_positive_terminal_category():
    decision = classify_outcome(
        RawCallOutcome(
            kind=RawOutcomeKind.PROTOCOL_ERROR,
            http_status=502,
            error_code="upstream_protocol_error",
            redacted_message=None,
            stream_started=True,
            model_id="upstream-first",
            source_id="src_route006",
        )
    )

    assert decision.action == "surface"
    assert decision.reason is None
    assert decision.error_code == "upstream_protocol_error"


@pytest.mark.parametrize(
    ("outcome", "expected_category"),
    [
        (
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=True,
                model_id="upstream-first",
                source_id="src_route006",
            ),
            "served",
        ),
        (
            RawCallOutcome(
                kind=RawOutcomeKind.HTTP_ERROR,
                http_status=403,
                error_code="permission_error",
                redacted_message=None,
                stream_started=True,
                model_id="upstream-first",
                source_id="src_route006",
            ),
            "request_nonfallback",
        ),
        (
            RawCallOutcome(
                kind=RawOutcomeKind.PROTOCOL_ERROR,
                http_status=502,
                error_code=None,
                redacted_message=None,
                stream_started=True,
                model_id="upstream-first",
                source_id="src_route006",
            ),
            "upstream_protocol",
        ),
        (
            RawCallOutcome(
                kind=RawOutcomeKind.NETWORK_ERROR,
                http_status=200,
                error_code="engine_down",
                redacted_message="loopback transport failed",
                stream_started=True,
                model_id="upstream-first",
                source_id="src_route006",
            ),
            "engine_down",
        ),
        (
            RawCallOutcome(
                kind=RawOutcomeKind.NETWORK_ERROR,
                http_status=None,
                error_code=None,
                redacted_message=None,
                stream_started=True,
                model_id="upstream-first",
                source_id="src_route006",
            ),
            "fallback_source",
        ),
    ],
)
def test_terminal_outcome_category_authority_has_a_behavior_consumer(
    outcome: RawCallOutcome,
    expected_category: str,
) -> None:
    assert terminal_outcome_category(
        outcome,
        classify_outcome(outcome),
    ) == expected_category


_REQUEST_FAMILY_CODES = (
    "invalid_request_error", "invalid_parameter", "validation_error",
    "context_length_exceeded", "request_too_large", "model_not_found", "not_found_error",
)


@pytest.mark.parametrize("code", _REQUEST_FAMILY_CODES)
@pytest.mark.parametrize(
    ("status", "action", "reason", "cooldown_seconds"),
    [
        # The status says the request is at fault: the code is believed.
        (400, "surface", None, 0),
        (413, "surface", None, 0),
        (422, "surface", None, 0),
        # The status says something other than the request failed the call.
        (408, "fallback", "server_error", 30),
        (429, "fallback", "rate_limited", 60),
        (500, "fallback", "server_error", 30),
        (502, "fallback", "server_error", 30),
        (503, "fallback", "server_error", 30),
        (504, "fallback", "server_error", 30),
    ],
)
def test_a_status_that_clears_the_request_outranks_a_request_family_code(
    code, status, action, reason, cooldown_seconds,
) -> None:
    """Scenario: MH-ROUTING-014 -- relays wrap their own timeouts and stalls in a request-class code (#2260).

    Such a code beside a timeout, limit or server status cannot show that no
    Source could serve the request, so the call falls back and its Source cools.
    """

    decision = classify_outcome(
        RawCallOutcome(
            kind=RawOutcomeKind.HTTP_ERROR,
            http_status=status,
            error_code=None,
            redacted_message=None,
            stream_started=False,
            model_id="upstream-first",
            source_id="src_route040",
            error_type=code,
        )
    )

    if code == "model_not_found":
        action, reason, cooldown_seconds = "fallback", "model_unavailable", 0
    assert (decision.action, decision.reason, decision.cooldown_seconds) == (action, reason, cooldown_seconds)
    if action == "surface":
        assert decision.error_code == "upstream_request_invalid"


def test_a_stalled_relay_wrapped_in_a_request_class_code_falls_back_and_cools_its_source(tmp_path):
    """Scenario: MH-ROUTING-014 -- the reported shape: a relay's idle timeout typed ``invalid_request_error`` on a 504 (#2260)."""

    first = _source("src_route041", ("upstream-first",))
    second = _source("src_route042", ("upstream-second",))
    config = _config([first, second])
    config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=(
            ModelHubRouteHopConfig(first.id, "upstream-first"),
            ModelHubRouteHopConfig(second.id, "upstream-second"),
        )
    )
    adapter = FakeAdapter()
    adapter.outcomes.extend(
        (
            RawCallOutcome(
                kind=RawOutcomeKind.HTTP_ERROR,
                http_status=504,
                error_code=None,
                redacted_message=None,
                stream_started=False,
                model_id="upstream-first",
                source_id=first.id,
                error_type="invalid_request_error",
                upstream_detail="upstream stream idle for 3m0s",
            ),
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=False,
                model_id="upstream-second",
                source_id=second.id,
            ),
        )
    )
    service, store, _ = _service(tmp_path, config, adapter)

    resolved = asyncio.run(service.resolve(backend="claude", model_id="claude-opus-4-6", request={}))

    assert resolved.source_id == second.id
    assert adapter.invocations == [(first.id, "upstream-first"), (second.id, "upstream-second")]
    cooled = store.load().sources[0].state_for("upstream-first")
    assert cooled.status == "cooldown" and cooled.retry_at is not None
    assert sorted((event["kind"], event["from_source"], event["to_source"], event["reason"]) for event in service.events.list()) == [
        ("cooldown", first.id, None, "server_error"),
        ("switch", first.id, second.id, "server_error"),
    ]


_NAMED = 'Model "upstream-first" is not supported by any configured account in this group'


@pytest.mark.parametrize(("status", "kind", "code", "text", "falls_back"), [
    # The kind of a 404, as Anthropic and Google, vLLM and Moonshot spell it, about this very model.
    (404, "not_found_error", None, _NAMED, True), (404, "not_found_error", None, "model: Upstream-First", True),
    (404, "NotFoundError", None, _NAMED, True), (404, "resource_not_found_error", None, _NAMED, True),
    # A code of the provider's own that names the model needs no text.
    (400, "invalid_model", "1500", None, True), (503, "new_api_error", "model_not_available", None, True),
    # The same kind for something else: a file, a thread the provider has dropped, or nothing named at all.
    (404, "not_found_error", None, "File not found: file_011C", False),
    (404, "not_found_error", None, "thread: cannot continue this thread. Send the full conversation in a new create request.", False),
    (404, "not_found_error", None, None, False),
    # A code that says what it was, beside the generic kind.
    (404, "not_found_error", "previous_response_not_found", _NAMED, False), (404, "not_found_error", "thread_not_found", None, False),
    # A bad request in kind, and in words a model that is not served, as public gateways and providers put it: OpenAI,
    # OpenRouter, Mistral, ChatGPT; DeepSeek, Alibaba, SiliconFlow and Zhipu do not repeat the name.
    (400, "invalid_request_error", None, 'Model "upstream-first" cannot be resolved to any platform in this composite group '
                                         "(no explicit route or built-in detector match)", True),
    (404, "invalid_request_error", None, _NAMED, True), (400, "not_found_error", None, _NAMED, True),
    (400, "invalid_request_error", None, "The model `upstream-first` does not exist or you do not have access to it.", True),
    (400, None, "400", "upstream-first is not a valid model ID", True), (400, None, "1500", "Invalid model: upstream-first", True),
    (404, "resource_not_found_error", None, "Not found the model upstream-first or Permission denied", True),
    (400, None, None, "No available channel for model upstream-first under group default (distributor)", True),
    (400, None, None, "The 'upstream-first' model is not supported when using Codex with a ChatGPT account.", True),
    (400, "invalid_request_error", "invalid_request_error", "Model Not Exist", True),
    (400, None, "20012", "Model does not exist. Please check it carefully.", True), (400, None, "1211", "模型不存在，请检查模型代码。", True),
    (400, "invalid_request_error", "1211", "[1211][模型不存在，请检查模型代码。][20260723142613ab]", True),
    (400, "InvalidParameter", "InvalidParameter", "Model not exist.", True), (404, None, "404", "No endpoints found for upstream-first.", True),
    # A request that names the model can be a bad one all the same.
    (400, "invalid_request_error", None, "upstream-first does not support this parameter", False),
    (400, "invalid_request_error", None, "Model upstream-first is not supported with this tool type", False),
    (400, "invalid_request_error", None, "Model upstream-first does not support images", False),
    (400, "invalid_request_error", None, "The model upstream-first does not support reasoning effort 'xhigh'", False),
    (400, "invalid_request_error", None, "max_tokens is too large for upstream-first: 200000", False),
    (400, "invalid_request_error", None, "Invalid model upstream-first parameter: reasoning.effort", False),
    (404, None, "404", "No endpoints found for upstream-first that support tool use.", False),
    (404, None, "404", "No endpoints found for upstream-first matching your data policy (Zero Data Retention).", False),
    # A longer name, a version or a variant of it.
    (400, None, "400", "Unknown model: upstream-first.2", False), (404, None, "404", "No endpoints found for upstream-first:free.", False),
    # A telling code beside the words of a missing model.
    (400, "invalid_request_error", "context_length_exceeded", "Model Not Exist", False),
    # The person's own words, quoted back.
    (400, "invalid_request_error", None, "Your input was flagged: 'Unknown model upstream-first'", False),
    (400, "invalid_request_error", None, "messages.0: unexpected text \"Model upstream-first does not exist\"", False),
    (400, "invalid_request_error", None, "model: upstream-first, file file_011C: not found", False),
    (400, "invalid_request_error", None, "Model upstream-first-mini does not exist", False),
    (400, "invalid_request_error", None, "The tool result says: Model Not Exist", False),
    (400, "invalid_request_error", "context_length_exceeded", "Unknown model upstream-first", False),
    (400, "invalid_model_output", None, None, False),
])
def test_a_missing_model_is_told_from_everything_else_that_is_not_found(status, kind, code, text, falls_back):
    """MH-ROUTING-010: only a Source that does not serve the model is passed over; a bad request is not repeated elsewhere."""

    decision = classify_outcome(RawCallOutcome(
        kind=RawOutcomeKind.HTTP_ERROR, http_status=status, error_type=kind, error_code=code, redacted_message=None,
        stream_started=False, model_id="upstream-first", source_id="src_route041", upstream_detail=text,
    ))
    expected = ("fallback", "model_unavailable", None) if falls_back else ("surface", None, "upstream_request_invalid")
    assert (decision.action, decision.reason, decision.error_code) == expected
    assert decision.cooldown_seconds == 0


def _google_lost_it(**changes):
    return replace(RawCallOutcome(
        kind=RawOutcomeKind.HTTP_ERROR, http_status=404, error_code=None, redacted_message=None, stream_started=False,
        model_id="opus-local", source_id="src_route041", upstream_detail="Requested entity was not found.",
    ), **changes)


@pytest.mark.parametrize("codes", [(), ("NOT_FOUND",), ("NOT_FOUND", "404"), ("not_found_error",), ("invalid_request_error", "404")])
def test_a_passing_404_of_google_is_tried_again(codes):
    """MH-ROUTING-010: seen twice in a month of heavy use, each time served seconds later; nothing is wrong with the request."""

    decision = classify_outcome(_google_lost_it(error_candidates=codes))
    assert (decision.action, decision.reason, decision.retry_delays, decision.write_health) == (
        "fallback", "server_error", (1, 2, 4, 8, 16, 30), False,
    )


@pytest.mark.parametrize(("changes", "listed"), [
    ({}, False),  # A model the Source does not list: there is no reason to believe it was ever served.
    ({"stream_started": True}, True),
    ({"http_status": 400}, True),
    ({"error_candidates": ("not_found_error", "previous_response_not_found")}, True),
    ({"upstream_detail": "File not found: file_011C"}, True),
    ({"upstream_detail": "The tool said: Requested entity was not found."}, True),
    ({"upstream_detail": None}, True),
])
def test_any_other_not_found_still_ends_the_request(changes, listed):
    decision = classify_outcome(_google_lost_it(**changes), inventory_member=listed)
    assert (decision.action, decision.reason, decision.error_code) == ("surface", None, "upstream_request_invalid")


def test_a_passing_404_of_google_is_answered_by_the_next_attempt(tmp_path):
    from datetime import timedelta
    from core.handlers.model_hub.retry import RecoveryPolicy

    source = _source("src_route041", ("opus-local",))
    config = _config([source])
    config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(source.id, "opus-local"),))
    clock, mono, sleeps = [datetime(2026, 12, 31, 12, 44, tzinfo=timezone.utc)], [0.0], []

    async def pause(seconds: float) -> None:
        sleeps.append(seconds)
        mono[0] += seconds
        clock[0] += timedelta(seconds=seconds)

    service, store, adapter = _service(tmp_path, config)
    service.now = lambda: clock[0]
    service.recovery = RecoveryPolicy(
        now=lambda: clock[0], monotonic=lambda: mono[0], jitter=lambda low, _high: low, sleep=pause,
    )
    before = store.load().sources[0].state.to_payload()
    adapter.outcomes.extend((_google_lost_it(), RawCallOutcome(
        kind=RawOutcomeKind.SUCCESS, http_status=200, error_code=None, redacted_message=None, stream_started=True,
        model_id="opus-local", source_id=source.id, recovery_verified=True,
    )))
    resolved = asyncio.run(service.resolve_with_recovery(backend="claude", model_id="claude-opus-4-6", request={}))
    assert (resolved.source_id, len(adapter.invocations), sleeps) == (source.id, 2, [1.0])
    assert store.load().sources[0].state.to_payload() == before


@pytest.mark.parametrize("code", ["model_not_found", "unknown_model"])
def test_typed_model_error_after_output_remains_terminal(code):
    outcome = RawCallOutcome(
        kind=RawOutcomeKind.HTTP_ERROR, http_status=200, error_code=code,
        redacted_message=None, stream_started=True, model_id="actual", source_id="src_route041",
    )
    decision = classify_outcome(outcome)
    assert (decision.action, decision.reason, decision.error_code) == ("surface", None, "upstream_request_invalid")


@pytest.mark.parametrize("exhausted", [False, True], ids=["handoff", "exhausted"])
def test_named_model_refusals_walk_mapped_hops_without_changing_health(tmp_path, exhausted):
    """MH-ROUTING-010: a missing model rules out one exact hop, not the whole Source or request."""
    first = _source("src_route041", ("stale", "new"))
    second = _source("src_route042", ("backup",))
    second.display_name = "Backup Source"
    config = _config([first, second])
    hops = [(first.id, "stale"), (first.id, "new"), (second.id, "backup")]
    config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=tuple(ModelHubRouteHopConfig(*hop) for hop in hops)
    )
    adapter = FakeAdapter()
    for (source_id, model), code in zip(hops, (None, "model_not_found", "unknown_model" if exhausted else None)):
        local = model == "stale"
        failed = local or code is not None
        adapter.outcomes.append(RawCallOutcome(
            kind=RawOutcomeKind.HTTP_ERROR if failed else RawOutcomeKind.SUCCESS,
            http_status=400 if local else 404 if failed else 200,
            error_type="invalid_request_error" if code else None, error_code=code, local_model_unregistered=local,
            source_id=source_id, model_id=model, stream_started=False, redacted_message=None,
        ))
    service, store, _ = _service(tmp_path, config, adapter)
    before = [s.state.to_payload() for s in store.load().sources]
    invoke = service.resolve_with_recovery(backend="claude", model_id="claude-opus-4-6", request={})
    if exhausted:
        with pytest.raises(ModelHubError) as raised:
            asyncio.run(invoke)
        assert (raised.value.code, raised.value.status) == ("model_unavailable", 400)
        copy = project_turn_outcome_copy(raised.value.turn_outcome)
        assert (copy.key, copy.params) == ("modelHub.launch.model_unavailable", {"model": "backup", "source": "Backup Source"})
        assert render_turn_outcome_copy(raised.value.turn_outcome, "en") == (
            "Backup Source does not offer backup right now. Choose another model."
        )
        assert render_turn_outcome_copy(raised.value.turn_outcome, "zh") == "Backup Source 现在不提供 backup，请换一个模型。"
    else:
        assert asyncio.run(invoke).source_id == second.id
    assert adapter.invocations == hops
    assert [s.state.to_payload() for s in store.load().sources] == before
    assert not service.recovery_annotations(store.load())
    assert [(e["kind"], e["reason"]) for e in service.events.list()] == ([] if exhausted else [("switch", "model_unavailable")])


@pytest.mark.parametrize("status", [401, 402, 403, 429, 500])
def test_machine_permission_denial_precedes_every_status_heuristic(
    tmp_path,
    status,
):
    source = _source("src_route006", ("upstream-first", "upstream-second"))
    config = _config([source])
    config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=(
            ModelHubRouteHopConfig(source.id, "upstream-first"),
            ModelHubRouteHopConfig(source.id, "upstream-second"),
        )
    )
    adapter = FakeAdapter()
    adapter.outcomes.extend(
        (
            RawCallOutcome(
                kind=RawOutcomeKind.HTTP_ERROR,
                http_status=status,
                error_code="permission_error",
                redacted_message=None,
                stream_started=False,
                model_id="upstream-first",
                source_id=source.id,
            ),
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=False,
                model_id="upstream-second",
                source_id=source.id,
            ),
        )
    )
    service, store, _ = _service(tmp_path, config, adapter)

    decisions = []
    with pytest.raises(ModelHubError) as exc:
        asyncio.run(
            service.resolve(
                backend="claude",
                model_id="claude-opus-4-6",
                request={},
                attempt_observer=lambda *args: decisions.append(args[5]),
            )
        )

    assert exc.value.code == "request_incompatible"
    assert exc.value.status == 403
    assert decisions[-1].action == "surface"
    assert adapter.invocations == [(source.id, "upstream-first")]
    assert adapter.capability_queries == []
    assert store.load().sources[0].state.status == "standby"
    assert BoundedEventLog(tmp_path / "events.json").list() == []


def test_request_nonfallback_surfaces_upstream_detail_without_persisting_it(tmp_path):
    source = _source("src_route031", ("upstream-first",))
    config = _config([source])
    config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "upstream-first"),)
    )
    detail = "Claude Code 2.1.261 does not support this model; 2.1.280 is required."
    adapter = FakeAdapter()
    adapter.outcomes.append(
        RawCallOutcome(
            kind=RawOutcomeKind.HTTP_ERROR,
            http_status=400,
            error_code=None,
            error_type="invalid_request_error",
            redacted_message="upstream returned HTTP 400",
            stream_started=False,
            model_id="upstream-first",
            source_id=source.id,
            upstream_detail=detail,
        )
    )
    service, store, _ = _service(tmp_path, config, adapter)

    with pytest.raises(ModelHubError) as exc:
        asyncio.run(
            service.resolve(backend="claude", model_id="claude-opus-4-6", request={})
        )

    assert exc.value.turn_outcome is not None
    assert exc.value.turn_outcome.upstream_detail == detail
    copy = project_turn_outcome_copy(exc.value.turn_outcome)
    assert copy is not None
    assert copy.key == "modelHub.launch.request_incompatible_detail"
    assert copy.params["detail"] == detail
    assert store.load().sources[0].state.status == "standby"
    persisted = "".join(
        path.read_text(encoding="utf-8") for path in tmp_path.rglob("*.json")
    )
    assert detail not in persisted


@pytest.mark.parametrize("listed", [False, True], ids=["manual-unlisted", "manual-listed"])
@pytest.mark.parametrize("status", [400, 402, 404, 405, 408, 409, 413, 415, 422, 499])
@pytest.mark.parametrize("body", [b"<html>not found</html>", b"model unavailable", b'{"error":{"code":"relay_opaque"}}'])
def test_unrecognized_request_4xx_does_not_block_other_models(tmp_path, status, body, listed):
    """MH-ROUTING-016: opaque request failures cannot poison the whole relay.

    Parse a real non-standard body, settle through resolve, then invoke another
    model on that Source. Classification-only assertions miss health writes.
    """
    from vibe.model_hub_runtime.client import ProtocolObservation, _reduce_protocol_observation
    from vibe.model_hub_runtime.state import SourceRecord

    source = _source("src_request01", ("claude-opus-4-6", "unlisted") if listed else ("claude-opus-4-6",))
    config = _config([source])
    config.agents["claude"].models.append(ModelHubBackendModelConfig(id="unlisted"))
    config.agents["claude"].routes["unlisted"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "unlisted"),)
    )
    service, store, adapter = _service(tmp_path, config)
    outcome = _reduce_protocol_observation(
        ProtocolObservation(
            outcome="failed_terminal", error_payload=body,
            error_envelope_paths=(("error",),), message=f"upstream returned HTTP {status}",
        ),
        source=SourceRecord(
            source_id=source.id, vendor=source.vendor, protocol=source.protocol,
            base_url=source.base_url, credential_ref=source.credential_ref,
            allowed_origins=(), model_ids=tuple(model.id for model in source.models), prefix="fixture",
        ),
        model_id="unlisted", http_status=status, stream_started=False,
    )
    assert outcome is not None
    adapter.outcomes.append(outcome)
    before = store.load().to_payload()
    with pytest.raises(ModelHubError) as refused:
        asyncio.run(service.resolve(backend="claude", model_id="unlisted", request={}))
    assert refused.value.code == "upstream_request_invalid"
    assert refused.value.status == 400
    assert refused.value.turn_outcome.discriminator == "request_nonfallback"
    assert outcome.upstream_detail is None
    assert store.load().to_payload() == before
    assert service.recovery.annotations(store.load()) == {}
    assert service.events.list() == []
    assert adapter.invocations == [(source.id, "unlisted")]
    adapter.outcomes.append(RawCallOutcome(
        kind=RawOutcomeKind.SUCCESS, http_status=200, error_code=None, redacted_message=None,
        stream_started=False, source_id=source.id, model_id="claude-opus-4-6",
    ))
    result = asyncio.run(service.resolve(backend="claude", model_id="claude-opus-4-6", request={}))
    assert result.source_id == source.id
    assert adapter.invocations == [(source.id, "unlisted"), (source.id, "claude-opus-4-6")]


def test_runtime_tries_the_next_target_on_the_same_source_after_a_429(tmp_path):
    first = _source("src_route022", ("upstream-first", "upstream-second"))
    second = _source("src_route023", ("upstream-third",))
    config = _config([first, second])
    config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=(
            ModelHubRouteHopConfig(first.id, "upstream-first"),
            ModelHubRouteHopConfig(first.id, "upstream-second"),
            ModelHubRouteHopConfig(second.id, "upstream-third"),
        )
    )
    adapter = FakeAdapter()
    adapter.outcomes.extend(
        (
            RawCallOutcome(
                kind=RawOutcomeKind.HTTP_ERROR,
                http_status=429,
                error_code="rate_limit_error",
                redacted_message=None,
                stream_started=False,
                model_id="upstream-first",
                source_id=first.id,
            ),
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=False,
                model_id="upstream-second",
                source_id=first.id,
            ),
        )
    )
    service, _store, _ = _service(tmp_path, config, adapter)

    resolved = asyncio.run(
        service.resolve(
            backend="claude",
            model_id="claude-opus-4-6",
            request={},
        )
    )

    assert adapter.invocations == [
        (first.id, "upstream-first"),
        (first.id, "upstream-second"),
    ]
    assert resolved.model_id == "upstream-second"


def test_runtime_fallback_continues_when_recovery_blocks_runtime_state_save(tmp_path):
    first = _source("src_recovery001", ("upstream-first",))
    second = _source("src_recovery002", ("upstream-second",))
    config = _config([first, second])
    config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=(
            ModelHubRouteHopConfig(first.id, "upstream-first"),
            ModelHubRouteHopConfig(second.id, "upstream-second"),
        )
    )
    adapter = FakeAdapter()
    adapter.outcomes.extend(
        (
            RawCallOutcome(
                kind=RawOutcomeKind.HTTP_ERROR,
                http_status=429,
                error_code="rate_limit_error",
                redacted_message=None,
                stream_started=False,
                model_id="upstream-first",
                source_id=first.id,
            ),
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=False,
                model_id="upstream-second",
                source_id=second.id,
            ),
        )
    )
    service, store, _ = _service(tmp_path, config, adapter)
    store.recovery = True

    resolved = asyncio.run(
        service.resolve(
            backend="claude",
            model_id="claude-opus-4-6",
            request={},
        )
    )

    assert adapter.invocations == [
        (first.id, "upstream-first"),
        (second.id, "upstream-second"),
    ]
    assert resolved.source_id == second.id


@pytest.mark.parametrize("kind,second_status,expected", [
    ("api_key", None, "models.source.needs_action.credential_revoked"),
    ("subscription", 200, None),
    ("subscription", 401, "models.source.needs_action.oauth_expired"),
])
async def test_passed_source_diagnostic_401_vs_routed_401(tmp_path, kind, second_status, expected):
    from dataclasses import replace

    first = _source("src_authpass1", kind=kind)
    fallback = _source("src_authpass2", credential_ref="cred_other")
    service, store, adapter = _service(tmp_path, _config([first, fallback]))
    model = first.models[0].id
    ok = RawCallOutcome(kind=RawOutcomeKind.SUCCESS, recovery_verified=True, http_status=200,
                        error_code=None, redacted_message=None, stream_started=False, model_id=model, source_id=first.id)
    denied = replace(ok, kind=RawOutcomeKind.HTTP_ERROR, http_status=401, error_code="unauthorized", recovery_verified=False)
    adapter.outcomes.extend([ok, replace(denied, error_code="token_revoked"), denied])
    if second_status:
        adapter.refreshable_credential_refs.add(first.credential_ref)
        adapter.outcomes.append(ok if second_status == 200 else denied)
    if expected:
        adapter.outcomes.append(replace(ok, source_id=fallback.id))

    assert (await service.probe_source(first.id, {"model": model}))["reachable"]
    saved = store.load().to_payload()
    proof = saved["sources"][0]["manual_test_identity"]
    assert not (await service.probe_source(first.id, {"model": model}))["reachable"]
    assert store.load().to_payload() == saved
    assert not adapter.capability_queries
    result = await service.resolve(backend="claude", model_id=model, request={})
    assert result.source_id == (fallback.id if expected else first.id)
    assert not adapter.outcomes and adapter.capability_queries == [first.credential_ref]
    config = ModelHubConfig.from_payload(store.load().to_payload())
    service, _, _ = _service(tmp_path, config, adapter)
    for _ in range(2):
        row = next(row for row in await service.read_sources() if row["id"] == first.id)
        assert row["state"]["status"] == ("needs_action" if expected else "standby")
        assert row["state"].get("detail_key") == expected
    assert config.sources[0].manual_test_identity == proof


def test_static_api_key_401_falls_through_without_retry(tmp_path):
    """MH-ROUTING-016: opaque request 4xx policy never weakens static 401 blockers."""
    first = _source(
        "src_static401a",
        credential_ref="cred_static401",
    )
    second = _source(
        "src_static401b",
        credential_ref="cred_fallback401",
    )
    config = _config([first, second])
    adapter = FakeAdapter()
    adapter.outcomes.extend(
        (
            RawCallOutcome(
                kind=RawOutcomeKind.HTTP_ERROR,
                http_status=401,
                error_code="unauthorized",
                redacted_message=None,
                stream_started=False,
                model_id="claude-opus-4-6",
                source_id=first.id,
            ),
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=False,
                model_id="claude-opus-4-6",
                source_id=second.id,
            ),
        )
    )
    service, store, _ = _service(tmp_path, config, adapter)

    resolved = asyncio.run(
        service.resolve(
            backend="claude",
            model_id="claude-opus-4-6",
            request={},
        )
    )

    assert adapter.invocations == [
        (first.id, "claude-opus-4-6"),
        (second.id, "claude-opus-4-6"),
    ]
    assert adapter.capability_queries == ["cred_static401"]
    assert resolved.source_id == second.id
    persisted = next(item for item in store.load().sources if item.id == first.id)
    assert persisted.state_for("claude-opus-4-6").status == "needs_action"
    assert persisted.state_for("claude-opus-4-6").detail_key == (
        "models.source.needs_action.credential_revoked"
    )


def test_401_retry_depends_on_credential_capability_not_source_kind(tmp_path):
    source = _source(
        "src_refresh401",
        credential_ref="cred_refresh401",
    )
    config = _config([source])
    adapter = FakeAdapter()
    adapter.refreshable_credential_refs.add("cred_refresh401")
    adapter.outcomes.extend(
        (
            RawCallOutcome(
                kind=RawOutcomeKind.HTTP_ERROR,
                http_status=401,
                error_code="unauthorized",
                redacted_message=None,
                stream_started=False,
                model_id="claude-opus-4-6",
                source_id=source.id,
            ),
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=False,
                model_id="claude-opus-4-6",
                source_id=source.id,
            ),
        )
    )
    service, store, _ = _service(tmp_path, config, adapter)
    request = ModelHubRequest(
        {"reasoning": {"effort": "high", "summary": "auto"}},
        protocol="openai_responses",
        headers={"x-test": "preserved"},
    )

    resolved = asyncio.run(
        service.resolve(
            backend="claude",
            model_id="claude-opus-4-6",
            request=request,
        )
    )

    assert adapter.invocations == [
        (source.id, "claude-opus-4-6"),
        (source.id, "claude-opus-4-6"),
    ]
    assert adapter.capability_queries == ["cred_refresh401"]
    assert len(adapter.invocation_requests) == 2
    for attempt in adapter.invocation_requests:
        assert attempt == request
        assert attempt.protocol == request.protocol
        assert attempt.headers == request.headers
    assert resolved.source_id == source.id
    assert store.load().sources[0].state.status == "standby"


@pytest.mark.parametrize(("efforts", "provenance"), [
    ([], None), ([], "catalog"),
    *[(efforts, provenance) for efforts in (["low"], ["high"])
      for provenance in ("user", "catalog", "upstream")],
])
@pytest.mark.parametrize("effort", ["high", "none"])
def test_runtime_preserves_reasoning_intent_across_provider_fallback(tmp_path, efforts, provenance, effort):
    first = _source("src_effort001", ("upstream-first",))
    second = _source("src_effort002", ("upstream-second",))
    first.models[0].reasoning_efforts = ["high"]
    second.models[0].reasoning_efforts = efforts
    second.models[0].reasoning_efforts_source = provenance
    config = _config([first, second])
    config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=(
            ModelHubRouteHopConfig(first.id, "upstream-first"),
            ModelHubRouteHopConfig(second.id, "upstream-second"),
        )
    )
    adapter = FakeAdapter()
    adapter.outcomes.extend(
        (
            RawCallOutcome(
                kind=RawOutcomeKind.HTTP_ERROR,
                http_status=429,
                error_code="rate_limit_error",
                redacted_message=None,
                stream_started=False,
                model_id="upstream-first",
                source_id=first.id,
            ),
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=False,
                model_id="upstream-second",
                source_id=second.id,
            ),
        )
    )
    service, _store, _ = _service(tmp_path, config, adapter)
    request = ModelHubRequest(
        {"reasoning": {"effort": effort, "summary": "auto"}},
        protocol="openai_responses",
        headers={"x-test": "preserved"},
    )
    observed_attempts = []

    resolved = asyncio.run(
        service.resolve(
            backend="claude",
            model_id="claude-opus-4-6",
            request=request,
            attempt_observer=lambda *args: observed_attempts.append(args),
        )
    )

    assert resolved.source_id == second.id
    assert adapter.invocation_requests[0]["reasoning"] == {
        "effort": effort,
        "summary": "auto",
    }
    assert adapter.invocation_requests[1] == request
    assert request["reasoning"] == {"effort": effort, "summary": "auto"}
    assert adapter.invocation_requests[1].protocol == "openai_responses"
    assert adapter.invocation_requests[1].headers == {"x-test": "preserved"}
    started = [attempt for attempt in observed_attempts if attempt[4] is None]
    assert [attempt[0] for attempt in started] == [first.id, second.id]
    assert started[0][6:] == ((), (), None)
    assert started[1][6:] == ((), (), None)


@pytest.mark.parametrize("payload", [
    {"reasoning_effort": "high"},
    {"reasoning_effort": "none"},
    {"reasoning_effort": "future-tier"},
    {"reasoning": {"effort": "high", "summary": "auto"}},
    {"reasoning": {"effort": "none"}},
    {"thinking": {"type": "enabled", "budget_tokens": 4096}},
    {"thinking": {"type": "disabled"}},
    {"thinking": {"type": "adaptive"}, "output_config": {"effort": "max"}},
    {"reasoning": {"summary": "auto"}},
    {},
])
def test_runtime_preserves_request_when_provider_capability_is_unknown(tmp_path, payload):
    source = _source("src_effort003", ("upstream-model",))
    config = _config([source])
    config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "upstream-model"),)
    )
    adapter = FakeAdapter()
    adapter.outcomes.append(
        RawCallOutcome(
            kind=RawOutcomeKind.SUCCESS,
            http_status=200,
            error_code=None,
            redacted_message=None,
            stream_started=False,
            model_id="upstream-model",
            source_id=source.id,
        )
    )
    service, _store, _ = _service(tmp_path, config, adapter)
    request = ModelHubRequest(
        copy.deepcopy(payload),
        protocol="openai_chat",
        headers={"x-test": "preserved"},
    )

    resolved = asyncio.run(
        service.resolve(
            backend="claude",
            model_id="claude-opus-4-6",
            request=request,
        )
    )

    assert resolved.source_id == source.id
    assert adapter.invocation_requests[0] == payload
    assert request == payload
    assert adapter.invocation_requests[0].protocol == "openai_chat"
    assert adapter.invocation_requests[0].headers == {"x-test": "preserved"}


def test_runtime_leaves_protocol_reasoning_validation_to_the_adapter(tmp_path):
    source = _source("src_effort004", ("upstream-model",))
    source.models[0].reasoning_efforts = ["high"]
    config = _config([source])
    config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "upstream-model"),)
    )
    adapter = FakeAdapter()
    adapter.outcomes.append(
        RawCallOutcome(
            kind=RawOutcomeKind.SUCCESS,
            http_status=200,
            error_code=None,
            redacted_message=None,
            stream_started=False,
            model_id="upstream-model",
            source_id=source.id,
        )
    )
    service, _store, _ = _service(tmp_path, config, adapter)
    request = ModelHubRequest(
        {
            "reasoning_effort": "high",
            "reasoning": {"effort": "ultra", "summary": "auto"},
        },
        protocol="openai_responses",
        headers={},
    )

    resolved = asyncio.run(
        service.resolve(
            backend="claude",
            model_id="claude-opus-4-6",
            request=request,
        )
    )

    assert resolved.source_id == source.id
    assert adapter.invocation_requests[0]["reasoning_effort"] == "high"
    assert adapter.invocation_requests[0]["reasoning"] == {"effort": "ultra", "summary": "auto"}


def test_runtime_does_not_forward_an_unlisted_exact_id_or_alias_api_inventory():
    source = _source("src_route003", ("claude-opus-4-6-20260115",))
    config = _config([source], model="claude-opus-4-6-20260115")
    resolution = resolve_model_hub_turn(config, "claude", "claude-opus-4-6")
    assert resolution.source is None
    assert resolution.target_model == "claude-opus-4-6"
    assert resolution.route_origin is None
    assert resolution.route_reason == "route_unconfigured"


def test_resolution_preserves_unlisted_manual_target():
    source = _source("src_stale001", ("other-model",))
    config = _config([source], model="stale-model")
    resolution = resolve_model_hub_turn(config, "claude", "stale-model")
    assert resolution.matching_sources == (source,)
    assert resolution.candidates == (source,)
    assert resolution.unsupported_source_ids == ()
    assert resolution.projectable_hops == resolution.inspected_hops


def test_launch_failure_reports_retired_exact_hop():
    source = _source("src_launch001", ("stale-model",))
    source.models[0].retired = True
    config = _config([source], model="stale-model")
    resolution = resolve_model_hub_turn(config, "claude", "stale-model")

    projection = produce_turn_outcome(
        "turn.no_candidate.blocked",
        config=config,
        resolution=resolution,
    )
    facts = projection.supply_facts
    assert facts is not None
    copy = project_turn_outcome_copy(projection)

    assert copy is not None
    assert copy.key == "modelHub.launch.interrupted"
    assert facts.blockers == (
        TurnSupplyBlocker(source.display_name, "model_unsupported", source_id=source.id),
    )


def test_exact_hop_inspection_is_the_single_identity_and_supply_authority():
    source = _source("src_exact001", ("upstream-model",), vendor="openai")
    config = _config([source], model="menu-model")
    hop = ModelHubRouteHopConfig(source.id, "upstream-model")

    inspected = inspect_exact_hop(config, "opencode", "menu-model", hop)

    assert inspected.identity == (
        "opencode",
        "menu-model",
        source.id,
        "upstream-model",
    )
    assert inspected.configuration_eligible is True
    assert inspected.inventory_member is True
    assert inspected.supply_eligible is True
    assert inspected.runnable is True
    assert inspected.reason is None


def test_exact_hop_inspection_distinguishes_missing_inventory_from_empty_route():
    source = _source("src_exact002", ("actual-model",), vendor="openai")
    config = _config([source], model="menu-model")

    wrong = inspect_exact_hop(
        config,
        "opencode",
        "menu-model",
        ModelHubRouteHopConfig(source.id, "wrong-model"),
    )
    empty = inspect_exact_hop(config, "opencode", "menu-model", None)

    assert wrong.inventory_member is False
    assert wrong.supply_eligible is True
    assert wrong.runnable is True
    assert wrong.reason is None
    assert empty.identity == ("opencode", "menu-model", None, None)
    assert empty.reason == "route_unconfigured"


def test_explicit_opencode_selection_outside_menu_remains_visible(tmp_path):
    config = ModelHubConfig()
    config.agents["opencode"].mode = "hub"
    config.agents["opencode"].menu.checked = ["visible-model"]
    config.agents["opencode"].models = [
        ModelHubBackendModelConfig(id="visible-model", native_protocol="openai_responses")
    ]
    service, store, _ = _service(tmp_path, config)
    store.requested_models["opencode"] = "hidden-model"
    service.named_agents_override = lambda backend: (
        [("researcher", "hidden-model")] if backend == "opencode" else []
    )

    payload = service.get_agent_sources("opencode")
    resolution = resolve_model_hub_turn(
        config,
        "opencode",
        "hidden-model",
    )

    assert payload["selected_model_id"] == "hidden-model"
    assert payload["supply_status"] == "interrupted"
    assert payload["named_agents"] == [
        {
            "name": "researcher",
            "effective_model_id": "hidden-model",
            "supply_status": "interrupted",
            "route_reason": "route_unconfigured",
        }
    ]
    assert resolution.requested_model == "hidden-model"
    assert resolution.route_unconfigured is True
    assert resolution.route_reason == "route_unconfigured"


def test_direct_mode_rejects_chain_write_before_config_mutation(tmp_path):
    menu_model = "claude-opus-4-6"
    source = _source("src_direct01", (menu_model,))
    config = _config([source], model=menu_model)
    service, store, _ = _service(tmp_path, config)
    service.migration_guard = _idle_mode_guard
    asyncio.run(service.set_agent_mode("claude", "direct"))
    before = store.load().to_payload()

    with pytest.raises(ModelHubError) as exc:
        asyncio.run(
            service.set_agent_chain(
                "claude",
                menu_model,
                {"hops": []},
            )
        )

    assert exc.value.code == "direct_mode"
    assert store.load().to_payload() == before


@pytest.mark.parametrize(
    ("backend", "hidden_model"),
    [
        ("claude", "claude-hidden-model"),
        ("opencode", "hidden-model"),
    ],
)
def test_chain_write_rejects_models_outside_the_current_menu(
    tmp_path,
    backend,
    hidden_model,
):
    source = _source("src_menu0001", ("upstream-model",), vendor="openai")
    config = _config([source])
    config.agents["opencode"].menu.checked = ["visible-model"]
    config.agents["opencode"].models = [
        ModelHubBackendModelConfig(id="visible-model", native_protocol="openai_responses")
    ]
    config.agents["opencode"].routes["visible-model"] = ModelHubRouteConfig()
    service, store, _ = _service(tmp_path, config)
    before = store.load().to_payload()

    with pytest.raises(ModelHubError) as exc:
        asyncio.run(
            service.set_agent_chain(
                backend,
                hidden_model,
                {
                    "hops": [
                        {
                            "source_id": source.id,
                            "model_id": "upstream-model",
                        }
                    ]
                },
            )
        )

    assert exc.value.code == "mapping_target_unavailable"
    assert store.load().to_payload() == before


def test_engine_binding_preserves_empty_inventory(tmp_path):
    source = _source("src_empty01", (), vendor="openai")
    config = _config([source], model="requested")
    service, _store, _ = _service(tmp_path, config)

    assert len(service._bindings(config)) == 1
    assert service._bindings(config)[0].model_ids == ()


def test_agent_chain_projects_exact_hops_and_blockers(tmp_path):
    source = _source("src_chain001", ("other-model",))
    config = _config([source], model="stale-model")
    service, _, _ = _service(tmp_path, config)
    payload = service.agent_chain("claude", "stale-model")
    assert payload["chain"] == [
        {
            "source_id": source.id,
            "model_id": "stale-model",
            "channel": "hub",
            "health": "healthy",
            "runnable": True,
            "reason": None,
            "retry_at": None,
        }
    ]
    assert payload["current"] == {"source_id": source.id, "model_id": "stale-model"}
    assert payload["supply_state"] == "ok"


def test_set_agent_chain_returns_guarded_exact_route(tmp_path):
    menu_model = "claude-opus-4-6"
    first = _source("src_chain002", (menu_model,))
    second = _source("src_chain003", (menu_model,))
    config = _config([first, second], model=menu_model)
    service, store, _ = _service(tmp_path, config)
    result = asyncio.run(
        service.set_agent_chain(
            "claude",
            menu_model,
            {
                "hops": [
                    {"source_id": second.id, "model_id": menu_model},
                    {"source_id": first.id, "model_id": menu_model},
                ],
                "force": True,
            },
        )
    )
    assert result["removed_hops"] == []
    assert isinstance(result["interrupted"], list)
    assert [item["source_id"] for item in result["chain"]["chain"]] == [second.id, first.id]
    assert result["chain"]["current"] == {"source_id": second.id, "model_id": menu_model}
    assert [hop.source_id for hop in store.load().agents["claude"].routes[menu_model].hops] == [second.id, first.id]


def test_set_agent_chain_reports_removed_hops_and_syncs_transport_targets(tmp_path):
    menu_model = "claude-opus-4-6"
    # The `opus` alias rows inherit a Source's newest opus, so each Source lists
    # a newer one: the chain's own model is then asked of a Source only by the chain.
    first = _source("src_chain006", (menu_model, "claude-opus-4-7"))
    second = _source("src_chain007", (menu_model, "claude-opus-4-7"))
    config = _config([first, second], model=menu_model)
    service, _store, adapter = _service(tmp_path, config)

    result = asyncio.run(
        service.set_agent_chain(
            "claude",
            menu_model,
            {
                "hops": [{"source_id": first.id, "model_id": menu_model}],
                "force": True,
            },
        )
    )

    assert result["removed_hops"] == [
        {
            "backend": "claude",
            "menu_model": menu_model,
            "source_id": second.id,
            "model_id": menu_model,
            "position": 2,
        }
    ]
    assert len(adapter.synced) == 1
    assert menu_model not in adapter.synced[0][1].route_model_ids
    # An alias is asked of a Source by the member it selects, never by its own name.
    assert set(adapter.synced[0][1].route_model_ids) == {"claude-opus-4-7"}


def test_source_creation_cancellation_revokes_unsaved_credential(tmp_path):
    adapter = FakeAdapter()
    adapter.discovery_started = asyncio.Event()
    adapter.discovery_block = asyncio.Event()
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    async def scenario():
        task = asyncio.create_task(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Key",
                    "key": "sk-test-cancel-credential",
                }
            )
        )
        await adapter.discovery_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(store.load().sources) == 0
    assert adapter.revoked == ["cred_00000001"]


def test_source_creation_cancellation_during_provision_revokes_owned_credential(tmp_path):
    adapter = FakeAdapter()
    adapter.provision_started = asyncio.Event()
    adapter.provision_block = asyncio.Event()
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    async def scenario():
        task = asyncio.create_task(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Key",
                    "key": "sk-test-provision-cancel",
                }
            )
        )
        await adapter.provision_started.wait()
        task.cancel()
        adapter.provision_block.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert store.load().sources == []
    assert adapter.revoked == ["cred_00000001"]
    assert service.revocations.list() == []


def test_cancelled_owned_task_is_terminal_without_settlement_retry() -> None:
    async def scenario() -> None:
        async def cancelled_operation() -> None:
            raise asyncio.CancelledError

        task = asyncio.create_task(cancelled_operation())
        await asyncio.sleep(0)
        assert task.cancelled()
        with patch("core.handlers.model_hub.service.asyncio.shield") as shield:
            with pytest.raises(asyncio.CancelledError):
                await await_owned_task(task)
        shield.assert_not_called()

    asyncio.run(scenario())


def test_source_creation_cancellation_after_persist_keeps_source_and_credential(tmp_path):
    adapter = FakeAdapter()
    adapter.sync_started = asyncio.Event()
    adapter.sync_block = asyncio.Event()
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    async def scenario():
        task = asyncio.create_task(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Key",
                    "key": "sk-test-late-cancel",
                }
            )
        )
        await adapter.sync_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(store.load().sources) == 1
    assert store.load().sources[0].credential_ref == "cred_00000002"
    assert adapter.revoked == ["cred_00000001"]


def test_create_source_persists_only_the_response_proven_protocol(tmp_path):
    adapter = FakeAdapter(discovered=("gpt-5.6",))
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    result = asyncio.run(
        service.create_source(
            {
                "kind": "api_key",
                "vendor": "openai",
                "display_name": "Observed key",
                "key": "sk-test-response-proof",
                "protocol": "openai_responses",
            }
        )
    )

    assert adapter.observed_protocol_orders == [("openai_responses",)]
    assert result["source"]["protocol"] == "openai_responses"
    assert store.load().sources[0].protocol == "openai_responses"
    assert adapter.revoked == ["cred_00000001"]


def test_create_source_normalizes_vendor_before_matching_v1_placement(tmp_path):
    config = ModelHubConfig()
    opencode = config.agents["opencode"]
    opencode.mode = "hub"
    assert opencode.menu is not None
    opencode.menu.checked = ["gpt-5.6"]
    opencode.models = [
        ModelHubBackendModelConfig(
            id="gpt-5.6",
            native_protocol="openai_responses",
        )
    ]
    adapter = FakeAdapter(discovered=("gpt-5.6",))
    service, store, _ = _service(tmp_path, config, adapter)

    result = asyncio.run(
        service.create_source(
            {
                "kind": "api_key",
                "vendor": "OpenAI",
                "display_name": "Observed key",
                "key": "sk-test-vendor-normalization",
                "protocol": "openai_responses",
            }
        )
    )

    assert result["source"]["vendor"] == "openai"
    assert store.load().sources[0].vendor == "openai"
    assert any(
        position["backend"] == "opencode"
        and position["menu_model"] == "gpt-5.6"
        and position["model_id"] == "gpt-5.6"
        for position in result["added_to"]
    )


def test_ambiguous_observation_never_creates_a_source(tmp_path):
    adapter = FakeAdapter()
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.AMBIGUOUS,
        reachable=True,
        authenticated=True,
        protocol=None,
        discovery=ObservationDiscovery.NOT_ATTEMPTED,
        models=(),
    )
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    with pytest.raises(ModelHubError) as exc:
        asyncio.run(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "custom",
                    "display_name": "Ambiguous key",
                    "key": "sk-test-ambiguous",
                }
            )
        )

    assert exc.value.data["observation"]["outcome"] == "ambiguous"
    assert store.load().sources == []
    assert adapter.revoked == ["cred_00000001"]


def test_authentication_failure_observation_never_creates_a_source(tmp_path):
    adapter = FakeAdapter()
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.AUTHENTICATION_FAILED,
        reachable=True,
        authenticated=False,
        protocol=None,
        discovery=ObservationDiscovery.NOT_ATTEMPTED,
        models=(),
    )
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    with pytest.raises(ModelHubError) as exc:
        asyncio.run(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Rejected key",
                    "key": "sk-test-auth-rejected",
                }
            )
        )

    assert exc.value.data["observation"]["outcome"] == "authentication_failed"
    assert store.load().sources == []
    assert adapter.revoked == ["cred_00000001"]


def test_create_failure_preserves_human_safe_observation_detail(tmp_path):
    adapter = FakeAdapter()
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.AUTHENTICATION_FAILED,
        reachable=True,
        authenticated=False,
        protocol=None,
        discovery=ObservationDiscovery.NOT_ATTEMPTED,
        models=(),
    )
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    with pytest.raises(ModelHubError) as exc:
        asyncio.run(service.create_source({"kind": "api_key", "vendor": "custom", "key": "sk-test-detail"}))

    assert exc.value.code == "discovery_failed"
    assert exc.value.detail == "modelHub.errors.authentication_failed"
    assert exc.value.data["observation"]["outcome"] == "authentication_failed"
    assert store.load().sources == []


@pytest.mark.parametrize(
    ("adapter_result", "expected_outcome"),
    [
        (
            SourceObservation(
                outcome=ObservationOutcome.AUTHENTICATION_FAILED,
                reachable=True,
                authenticated=False,
                protocol=None,
                discovery=ObservationDiscovery.NOT_ATTEMPTED,
                models=(),
            ),
            ObservationOutcome.AUTHENTICATION_FAILED,
        ),
        (RuntimeError("injected adapter failure"), ObservationOutcome.ADAPTER_ERROR),
        (asyncio.TimeoutError(), ObservationOutcome.TIMEOUT),
    ],
)
def test_unsaved_observation_terminal_paths_revoke_before_settling(
    tmp_path,
    adapter_result,
    expected_outcome,
):
    adapter = FakeAdapter()
    if isinstance(adapter_result, SourceObservation):
        adapter.observation = adapter_result
    else:
        adapter.observation_error = adapter_result
    service, _, _ = _service(tmp_path, ModelHubConfig(), adapter)

    result = asyncio.run(
        service.observe_source(
            {
                "vendor": "anthropic",
                "base_url": None,
                "key": "sk-test-terminal-cleanup",
            }
        )
    )

    assert result["observation"]["outcome"] == expected_outcome.value
    assert adapter.revoked == ["cred_00000001"]


def test_service_accepts_authoritative_reachable_adapter_error(tmp_path):
    adapter = FakeAdapter()
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.ADAPTER_ERROR,
        reachable=True,
        authenticated=None,
        protocol=None,
        discovery=ObservationDiscovery.NOT_ATTEMPTED,
        models=(),
    )
    service, _, _ = _service(tmp_path, ModelHubConfig(), adapter)

    result = asyncio.run(
        service.observe_source(
            {
                "vendor": "custom",
                "base_url": "https://relay.example/v1",
                "key": "sk-test-reachable-adapter-error",
            }
        )
    )

    assert result["observation"] == {
        "contract_version": 23,
        "outcome": "adapter_error",
        "reachable": True,
        "authenticated": "unknown",
        "protocol": None,
        "discovery": "not_attempted",
        "models": [],
        "model_metadata": [],
    }


def test_unknown_adapter_error_does_not_claim_connection(tmp_path):
    adapter = FakeAdapter()
    adapter.observation_error = RuntimeError("injected adapter failure")
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    with pytest.raises(ModelHubError) as exc:
        asyncio.run(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "custom",
                    "display_name": "Unknown adapter failure",
                    "key": "sk-test-unknown-adapter-error",
                }
            )
        )

    assert exc.value.code == "discovery_failed"
    assert exc.value.detail == "modelHub.errors.adapter_error"
    assert exc.value.data["observation"] == {
        "contract_version": 23,
        "outcome": "adapter_error",
        "reachable": None,
        "authenticated": "unknown",
        "protocol": None,
        "discovery": "not_attempted",
        "models": [],
        "model_metadata": [],
    }
    assert store.load().sources == []
    assert adapter.revoked == ["cred_00000001"]


@pytest.mark.parametrize(
    "illegal_observation",
    [
        SourceObservation(
            outcome=ObservationOutcome.OBSERVED,
            reachable=True,
            authenticated=True,
            protocol=None,
            discovery=ObservationDiscovery.SUCCEEDED,
            models=(DiscoveredModel(id="claude-opus-4-6"),),
        ),
        SourceObservation(
            outcome=ObservationOutcome.OBSERVED,
            reachable=True,
            authenticated=True,
            protocol="anthropic",
            discovery=ObservationDiscovery.FAILED,
            models=(DiscoveredModel(id="claude-opus-4-6"),),
        ),
        SourceObservation(
            outcome=ObservationOutcome.AUTHENTICATION_FAILED,
            reachable=True,
            authenticated=True,
            protocol=None,
            discovery=ObservationDiscovery.NOT_ATTEMPTED,
            models=(),
        ),
        SourceObservation(
            outcome=ObservationOutcome.AMBIGUOUS,
            reachable=True,
            authenticated=False,
            protocol=None,
            discovery=ObservationDiscovery.NOT_ATTEMPTED,
            models=(),
        ),
        SourceObservation(
            outcome=ObservationOutcome.UNREACHABLE,
            reachable=True,
            authenticated=None,
            protocol=None,
            discovery=ObservationDiscovery.NOT_ATTEMPTED,
            models=(),
        ),
        SourceObservation(
            outcome=ObservationOutcome.ADAPTER_ERROR,
            reachable=True,
            authenticated=None,
            protocol="anthropic",
            discovery=ObservationDiscovery.NOT_ATTEMPTED,
            models=(),
        ),
        SourceObservation(
            outcome=ObservationOutcome.TIMEOUT,
            reachable=None,
            authenticated=None,
            protocol=None,
            discovery=ObservationDiscovery.NOT_ATTEMPTED,
            models=(DiscoveredModel(id="claude-opus-4-6"),),
        ),
    ],
    ids=[
        "observed_without_protocol",
        "failed_discovery_with_models",
        "auth_failed_but_authenticated",
        "ambiguous_but_rejected",
        "unreachable_but_reached",
        "adapter_error_with_protocol",
        "timeout_with_models",
    ],
)
def test_illegal_adapter_observation_is_never_previewed_and_revokes_the_credential(
    tmp_path,
    illegal_observation,
):
    adapter = FakeAdapter()
    adapter.observation = illegal_observation
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    with pytest.raises(ModelHubError) as exc:
        asyncio.run(
            service.observe_source(
                {
                    "vendor": "anthropic",
                    "base_url": None,
                    "key": "sk-test-illegal-observation",
                }
            )
        )

    assert (exc.value.code, exc.value.status) == ("discovery_failed", 502)
    assert store.load().sources == []
    assert adapter.revoked == ["cred_00000001"]


def test_unsaved_observation_cancellation_revokes_before_settling(tmp_path):
    adapter = FakeAdapter()
    adapter.discovery_started = asyncio.Event()
    adapter.discovery_block = asyncio.Event()
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    async def scenario():
        task = asyncio.create_task(
            service.observe_source(
                {
                    "vendor": "anthropic",
                    "base_url": None,
                    "key": "sk-test-observation-cancel",
                }
            )
        )
        await adapter.discovery_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert store.load().sources == []
    assert adapter.revoked == ["cred_00000001"]
    assert service.revocations.list() == []


def test_unsaved_observation_cancellation_during_cleanup_waits_then_raises(tmp_path):
    adapter = FakeAdapter()
    adapter.revoke_started = asyncio.Event()
    adapter.revoke_block = asyncio.Event()
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    async def scenario():
        task = asyncio.create_task(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Key",
                    "key": "sk-test-cleanup-cancel",
                }
            )
        )
        await adapter.revoke_started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        adapter.revoke_block.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert store.load().sources == []
    assert adapter.revoked == ["cred_00000001"]
    assert service.revocations.list() == []


def test_unsaved_observation_revoke_failure_is_journaled_and_reconciled(tmp_path):
    adapter = FakeAdapter()
    adapter.revoke_error = True
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    result = asyncio.run(
        service.observe_source(
            {
                "vendor": "anthropic",
                "base_url": None,
                "key": "sk-test-observation-revoke",
            }
        )
    )
    assert result["observation"]["protocol"] == "anthropic"
    assert "credential_ref" not in result["observation"]
    pending = service.revocations.list()
    assert len(pending) == 1
    assert pending[0].credential_ref == "cred_00000001"

    adapter.revoke_error = False
    repaired, _, _ = _service(tmp_path, store.load(), adapter)
    asyncio.run(repaired._ensure_engine_synced())
    assert repaired.revocations.list() == []
    assert adapter.revoked == ["cred_00000001"]


@pytest.mark.parametrize(
    "operation",
    ["observe", "create_source", "replace_credential", "retarget_base_url"],
)
def test_unsaved_observation_fails_when_cleanup_is_not_durable(tmp_path, operation):
    source = _source("src_cleanup01", vendor="custom")
    source.base_url = "https://old-relay.example/v1"
    adapter = FakeAdapter()
    adapter.revoke_error = True
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.AUTHENTICATION_FAILED,
        reachable=True,
        authenticated=False,
        protocol=None,
        discovery=ObservationDiscovery.NOT_ATTEMPTED,
        models=(),
    )
    service, store, _ = _service(tmp_path, _config([source]), adapter)
    before = store.load().to_payload()

    def fail_journal_write(*_args, **_kwargs):
        raise OSError("journal is unavailable")

    service.revocations.add = fail_journal_write
    mutation = {
        "observe": lambda: service.observe_source(
            {
                "vendor": "anthropic",
                "base_url": None,
                "key": "sk-test-observation-cleanup-failure",
            }
        ),
        "create_source": lambda: service.create_source(
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "Key",
                "key": "sk-test-create-cleanup-failure",
            }
        ),
        "replace_credential": lambda: service.replace_credential(
            source.id, {"key": "sk-test-replacement-cleanup-failure"}
        ),
        "retarget_base_url": lambda: service.patch_source(
            source.id, {"base_url": "https://new-relay.example/v1"}
        ),
    }[operation]

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(mutation())

    assert exc_info.value.code == "engine_down"
    assert store.load().to_payload() == before
    assert service.revocations.list() == []


def test_provision_cancellation_fails_when_cleanup_is_not_durable(tmp_path):
    adapter = FakeAdapter()
    adapter.provision_started = asyncio.Event()
    adapter.provision_block = asyncio.Event()
    adapter.revoke_error = True
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)

    def fail_journal_write(*_args, **_kwargs):
        raise OSError("journal is unavailable")

    service.revocations.add = fail_journal_write

    async def scenario():
        task = asyncio.create_task(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Key",
                    "key": "sk-test-provision-cancel-cleanup-failure",
                }
            )
        )
        await adapter.provision_started.wait()
        task.cancel()
        adapter.provision_block.set()
        with pytest.raises(ModelHubError) as exc_info:
            await task
        return exc_info.value

    refusal = asyncio.run(scenario())

    assert (refusal.code, refusal.status) == ("engine_down", 503)
    assert store.load().sources == []
    assert service.revocations.list() == []


def test_credential_cleanup_settlement_has_one_durable_boundary():
    from ast import AsyncFunctionDef, Attribute, Call, parse, walk
    from pathlib import Path

    root = Path(__file__).parents[1] / "core/handlers/model_hub"
    raw_cleanup_callers = set()
    for name in ("service.py", "service_hosted_tools.py", "service_usage_probe.py", "config_store.py"):
        tree = parse((root / name).read_text(encoding="utf-8"))
        raw_cleanup_callers.update(
            function.name
            for function in walk(tree)
            if isinstance(function, AsyncFunctionDef)
            and any(
                isinstance(node, Call)
                and isinstance(node.func, Attribute)
                and node.func.attr == "_rollback_credential"
                for node in walk(function)
            )
        )

    assert raw_cleanup_callers == {"_require_credential_cleanup"}


def test_created_source_cancellation_fails_when_cleanup_is_not_durable(tmp_path):
    adapter = FakeAdapter()
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)
    provision_credential = adapter.provision_credential
    provisioned = asyncio.Event()

    def fail_journal_write(*_args, **_kwargs):
        raise OSError("journal is unavailable")

    async def provision_then_lose_cleanup(*args):
        credential_ref = await provision_credential(*args)
        adapter.revoke_error = True
        service.revocations.add = fail_journal_write
        provisioned.set()
        return credential_ref

    adapter.provision_credential = provision_then_lose_cleanup

    async def scenario():
        task = asyncio.create_task(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Key",
                    "key": "sk-test-created-cancel-cleanup-failure",
                    "protocol": "anthropic",
                    "save_unverified": True,
                }
            )
        )
        # Save-time discovery now precedes provisioning. Hold the commit lock
        # to cancel after custody exists but before a Source can own it.
        await service._mutation_lock.acquire()
        try:
            await asyncio.wait_for(provisioned.wait(), timeout=1)
            task.cancel()
            with pytest.raises(ModelHubError) as exc_info:
                await task
            return exc_info.value
        finally:
            service._mutation_lock.release()

    refusal = asyncio.run(scenario())

    assert (refusal.code, refusal.status) == ("engine_down", 503)
    assert store.load().sources == []
    assert service.revocations.list() == []


def test_created_source_commit_failure_fails_when_cleanup_is_not_durable(tmp_path):
    adapter = FakeAdapter()
    adapter.revoke_error = True
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)
    journal_add = service.revocations.add

    def journal_only_the_observation(source_id, credential_ref):
        if source_id != "observation":
            raise OSError("journal is unavailable")
        return journal_add(source_id, credential_ref)

    def fail_save(*_args, **_kwargs):
        raise OSError("disk full")

    service.revocations.add = journal_only_the_observation
    store.save = fail_save

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Key",
                    "key": "sk-test-create-commit-cleanup-failure",
                }
            )
        )

    assert exc_info.value.code == "engine_down"
    assert store.load().sources == []
    assert {entry.source_id for entry in service.revocations.list()} == {"observation"}


def test_manual_model_delete_preserves_explicit_route(tmp_path):
    menu_model = "claude-opus-4-6"
    source = _source("src_manual003")
    source.models.append(ModelHubModelConfig(id="manual-model", provenance="manual"))
    config = _config([source], model=menu_model)
    config.agents["claude"].routes[menu_model] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "manual-model"),)
    )
    service, store, _ = _service(tmp_path, config)

    result = asyncio.run(service.delete_custom_model(source.id, "manual-model"))
    assert result["removed_hops"] == []
    assert store.load().agents["claude"].routes[menu_model].hops == config.agents["claude"].routes[menu_model].hops
    assert service.agent_chain("claude", menu_model)["current"]["model_id"] == "manual-model"


def test_delete_source_reports_and_then_prunes_exact_hops(tmp_path):
    menu_model = "claude-opus-4-6"
    source = _source("src_delete01", (menu_model,))
    config = _config([source], model=menu_model)
    service, store, _ = _service(tmp_path, config)
    with pytest.raises(ModelHubError) as exc:
        asyncio.run(service.delete_source(source.id))
    assert exc.value.code == "source_in_route_chain"
    assert menu_model in {hop["model_id"] for hop in exc.value.data["would_remove_hops"]}
    with pytest.raises(ModelHubError) as unconfirmed:
        asyncio.run(service.delete_source(source.id, force=True))
    assert unconfirmed.value.code == exc.value.code
    assert unconfirmed.value.data == exc.value.data
    result = asyncio.run(
        service.delete_source(
            source.id,
            force=True,
            confirmed_remove_hops=exc.value.data["would_remove_hops"],
            confirmed_interruptions=exc.value.data["would_interrupt"],
        )
    )
    assert result["removed_hops"]
    assert store.load().sources == []
    assert store.load().agents["claude"].routes == {}


def test_refresh_source_uses_guarded_success_shape(tmp_path):
    menu_model = "claude-opus-4-6"
    source = _source("src_refresh1", (menu_model,))
    config = _config([source], model=menu_model)
    adapter = FakeAdapter(discovered=("new-model",))
    service, store, _ = _service(tmp_path, config, adapter)
    with pytest.raises(ModelHubError) as refusal:
        asyncio.run(service.refresh_source(source.id))
    result = asyncio.run(service.refresh_source(
        source.id, force=True,
        confirmed_remove_hops=refusal.value.data["would_remove_hops"],
        confirmed_interruptions=refusal.value.data["would_interrupt"],
    ))
    assert set(result) == {"source", "removed_hops", "interrupted"}
    # The explicit route survives inventory loss, but inherited alias hops do not.
    assert result["removed_hops"] == refusal.value.data["would_remove_hops"]
    assert store.load().agents["claude"].routes[menu_model].hops == config.agents["claude"].routes[menu_model].hops


@pytest.mark.parametrize(
    ("inventory_case", "discovered"),
    [
        ("normal", ("claude-opus-4-6", "new-model")),
        ("empty", ()),
        ("failure", None),
        ("rejected", None),
    ],
)
@pytest.mark.parametrize("operation", ["refresh", "base_url", "credential"])
def test_inventory_mutations_keep_refresh_and_save_failure_contracts(
    tmp_path,
    operation,
    inventory_case,
    discovered,
):
    source = _source(
        "src_finalize1",
        ("claude-opus-4-6",),
        vendor="custom",
    )
    source.base_url = "https://old-relay.example/v1"
    source.last_discovered_at = "2026-07-22T03:00:00+00:00"
    source.state = ModelHubSourceStateConfig(
        status="error",
        detail_key="models.source.error.unclassified",
    )
    config = _config([source])
    adapter = FakeAdapter(discovered=discovered or ())
    if inventory_case in {"failure", "rejected"}:
        adapter.discovery_error = ModelDiscoveryError(
            "injected discovery failure",
            rejected_status=401 if inventory_case == "rejected" else None,
        )
    service, store, _ = _service(tmp_path, config, adapter)
    before = store.load().to_payload()

    def mutation(confirmation=None):
        confirmation = confirmation or {}
        if operation == "refresh":
            return service.refresh_source(source.id, **confirmation)
        if operation == "base_url":
            return service.patch_source(
                source.id,
                {
                    "base_url": "https://new-relay.example/v1",
                    **confirmation,
                },
            )
        return service.replace_credential(
            source.id,
            {"key": "replacement-key", **confirmation},
        )

    if inventory_case == "rejected" or (inventory_case == "failure" and operation == "refresh"):
        with pytest.raises(ModelHubError) as exc:
            asyncio.run(mutation())
        assert exc.value.code == "discovery_failed"
        if operation != "refresh":
            assert exc.value.status == 422
            assert exc.value.detail == "modelHub.errors.authentication_failed"
        assert store.load().to_payload() == before
        return

    if inventory_case == "empty":
        with pytest.raises(ModelHubError) as refusal:
            asyncio.run(mutation())
        confirmation = (
            {"force": True,
             "confirmed_remove_hops": refusal.value.data["would_remove_hops"],
             "confirmed_interruptions": refusal.value.data["would_interrupt"]}
            if operation == "refresh" else {"force": True, **refusal.value.data}
        )
        result = asyncio.run(mutation(confirmation))
    else:
        result = asyncio.run(mutation())
    persisted = store.load().sources[0]
    if inventory_case == "failure":
        # Inventory loss is not a key rejection: save the change pending, with
        # the exact prior inventory, its timestamp and all configured routes.
        assert persisted.verification_pending == persisted.credential_generation
        assert persisted.verification_pending is not None
        assert persisted.credential_ref != source.credential_ref
        assert persisted.models == source.models
        assert persisted.last_discovered_at == source.last_discovered_at
        assert persisted.base_url == (
            "https://new-relay.example/v1" if operation == "base_url" else source.base_url
        )
        assert store.load().to_payload()["agents"] == before["agents"]
        assert result["removed_hops"] == result["interrupted"] == []
        return
    response_source = result["source"]
    assert [model["retired"] for model in response_source["models"]] == [
        False
    ] * len(discovered)
    assert response_source["adopted_by"] == [
        {"backend": "claude", "menu_model": model}
        for model in (["claude-opus-4-6", "opus", "opus[1m]"] if discovered else ["claude-opus-4-6"])
    ] + [
        # No public catalog here: Vibey starts on the model the built-in menus know.
        {"backend": "vibey", "menu_model": "claude-opus-4-6"} for _ in discovered[:1]
    ]
    persisted_projection = {
        key: value
        for key, value in response_source.items()
        if key != "adopted_by"
    }
    for model in persisted_projection["models"]:
        model.pop("retired")
    assert persisted_projection == persisted.to_payload()
    assert persisted.state == ModelHubSourceStateConfig(status="standby")
    assert persisted.last_discovered_at is not None
    assert [model.id for model in persisted.models] == list(discovered)


_GAP_MENU_MODEL = "claude-opus-4-6"


def _catalog_renaming(service, model_id):
    baseline = next(
        agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "claude"
    )
    return baseline, [
        {**model, "display_name": "Renamed"} if model["id"] == model_id else model
        for model in baseline
    ]


_PREEXISTING_GAP_MUTATIONS = {
    "refresh_source": lambda service: service.refresh_source("src_gap00001"),
    "retarget_base_url": lambda service: service.patch_source(
        "src_gap00001", {"base_url": "https://new-relay.example/v1"}
    ),
    "replace_credential": lambda service: service.replace_credential(
        "src_gap00001", {"key": "replacement-key"}
    ),
    "set_agent_chain": lambda service: service.set_agent_chain(
        "claude",
        _GAP_MENU_MODEL,
        {
            "hops": [
                {"source_id": "src_gap00002", "model_id": _GAP_MENU_MODEL},
                {"source_id": "src_gap00001", "model_id": _GAP_MENU_MODEL},
            ]
        },
    ),
    "set_agent_sources": lambda service: service.set_agent_sources(
        "claude", {"order": ["src_gap00002", "src_gap00001"]}
    ),
    "set_agent_models": lambda service: service.set_agent_models(
        "claude", *_catalog_renaming(service, "claude-haiku-4-5")
    ),
    "delete_custom_model": lambda service: service.delete_custom_model(
        "src_gap00001", "manual-model"
    ),
    "delete_source": lambda service: service.delete_source("src_gap00003"),
}


@pytest.mark.parametrize("mutation", _PREEXISTING_GAP_MUTATIONS)
def test_guards_ignore_a_preexisting_unrelated_interruption(tmp_path, mutation):
    """Only interruptions a mutation introduces need confirmation."""
    first = _source("src_gap00001", (_GAP_MENU_MODEL,), vendor="custom")
    first.base_url = "https://old-relay.example/v1"
    first.models.append(ModelHubModelConfig(id="manual-model", provenance="manual"))
    second = _source("src_gap00002", (_GAP_MENU_MODEL,))
    unused = _source("src_gap00003", ("unused-model",))
    broken = _source("src_gap00004", ("other-model",), status="cooldown")
    broken.state = ModelHubSourceStateConfig(
        status="cooldown",
        retry_at="2099-01-01T00:00:00Z",
        detail_key="models.source.cooldown.rate_limited",
    )
    config = _config([first, second], model=_GAP_MENU_MODEL)
    config.sources.extend((unused, broken))
    config.agents["claude"].routes["claude-sonnet-4-6"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(broken.id, "other-model"),)
    )
    service, store, _ = _service(
        tmp_path, config, FakeAdapter(discovered=(_GAP_MENU_MODEL, "manual-model"))
    )
    before = store.load().to_payload()

    result = asyncio.run(_PREEXISTING_GAP_MUTATIONS[mutation](service))

    assert result.get("interrupted", []) == []
    assert result.get("removed_hops", []) == []
    assert store.load().to_payload() != before
    assert store.load().agents["claude"].routes["claude-sonnet-4-6"].hops == (
        ModelHubRouteHopConfig(broken.id, "other-model"),
    )


def test_direct_mode_refuses_chain_and_probe(tmp_path):
    config = ModelHubConfig()
    service, _, _ = _service(tmp_path, config)
    service.migration_guard = _idle_mode_guard
    asyncio.run(service.set_agent_mode("claude", "direct"))
    with pytest.raises(ModelHubError) as chain_error:
        service.agent_chain("claude", "claude-opus-4-6")
    assert chain_error.value.code == "direct_mode"
    with pytest.raises(ModelHubError) as probe_error:
        asyncio.run(service.probe_agent("claude", "claude-opus-4-6"))
    assert probe_error.value.code == "direct_mode"


def test_new_subscription_joins_only_the_agents_its_catalog_serves(tmp_path):
    """D1: eligible subscriptions join the end of each backend's saved default, never its overrides."""
    key = _source("src_placekey01", ("claude-opus-4-6",))
    other_key = _source("src_placekey02")
    config = _config([key, other_key])
    config.agents["claude"].sources.order = [other_key.id, key.id]
    override = config.agents["claude"].routes["claude-opus-4-6"].to_payload()
    service, _, _ = _service(tmp_path, config)
    chatgpt = _source("src_placegpt01", ("gpt-5.5",), kind="subscription", vendor="openai")
    claude = _source("src_placeclaude", ("claude-opus-4-6",), kind="subscription")
    gemini = _source("src_placegemini", ("gemini-3-pro",), kind="subscription", vendor="gemini")
    bundle = _source("src_placebundle", ("claude-opus-4-6", "gpt-5.5"), kind="subscription", vendor="opencode")
    for source in (chatgpt, claude, gemini, bundle):
        config.sources.append(source)
        service._apply_source_placement(config, source)
    order = {backend: config.agents[backend].sources.order for backend in ("claude", "codex", "opencode")}
    assert order["claude"] == [other_key.id, key.id, claude.id, bundle.id]
    assert order["codex"] == [key.id, other_key.id, chatgpt.id, bundle.id]
    assert order["opencode"] == [key.id, other_key.id, chatgpt.id, claude.id, gemini.id, bundle.id]
    assert config.agents["claude"].routes["claude-opus-4-6"].to_payload() == override


def test_new_subscription_without_a_catalog_joins_its_vendor_agent(tmp_path):
    config = _config([])
    service, _, _ = _service(tmp_path, config)
    chatgpt = _source("src_placeempty", (), kind="subscription", vendor="openai")
    config.sources.append(chatgpt)
    service._apply_source_placement(config, chatgpt)
    assert [backend for backend in ("claude", "codex", "opencode") if chatgpt.id in config.agents[backend].sources.order] == ["codex", "opencode"]


def test_new_subscription_ahead_of_its_agents_menu_still_joins_its_vendor_agent(tmp_path):
    config = _config([])
    service, _, _ = _service(tmp_path, config)
    chatgpt = _source("src_placeahead", ("gpt-9-preview",), kind="subscription", vendor="openai")
    config.sources.append(chatgpt)
    service._apply_source_placement(config, chatgpt)
    assert config.agents["codex"].models
    assert [backend for backend in ("claude", "codex", "opencode") if chatgpt.id in config.agents[backend].sources.order] == ["codex", "opencode"]


def test_openrouter_in_flight_credit_402_retries_with_short_backoff_without_poisoning_source(tmp_path):
    """#4866: OpenRouter's transient in-flight credit 402 must retry quickly and never say switching will not help."""
    from datetime import datetime, timedelta, timezone
    from core.handlers.model_hub.retry import RECOVERY_EXHAUSTED_CODE, RecoveryPolicy
    from vibe.model_hub_runtime.client import ProtocolObservation, _reduce_protocol_observation
    from vibe.model_hub_runtime.state import SourceRecord

    detail = (
        "This request would exceed your available credits given your current in-flight requests. "
        "Retry after in-flight requests settle, or add credits."
    )
    body = json.dumps({"error": {"message": detail, "code": 402}}).encode("utf-8")
    source = replace(
        _source("src_openrouter01", ("openai/gpt-6.2-sol",), vendor="openrouter"),
        protocol="openai_chat",
        base_url="https://openrouter.ai/api/v1",
    )
    config = ModelHubConfig(sources=[source])
    config.agents["vibey"].mode = "hub"
    config.agents["vibey"].models = [ModelHubBackendModelConfig(id="openai/gpt-6.2-sol")]
    config.agents["vibey"].sources.order = [source.id]
    config.agents["vibey"].routes["openai/gpt-6.2-sol"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "openai/gpt-6.2-sol"),)
    )

    outcome = _reduce_protocol_observation(
        ProtocolObservation(
            outcome="failed_terminal",
            error_payload=body,
            error_envelope_paths=(("error",),),
            message="upstream returned HTTP 402",
        ),
        source=SourceRecord(
            source_id=source.id,
            vendor=source.vendor,
            protocol=source.protocol,
            base_url=source.base_url,
            credential_ref=source.credential_ref,
            allowed_origins=(),
            model_ids=("openai/gpt-6.2-sol",),
            prefix="openrouter",
        ),
        model_id="openai/gpt-6.2-sol",
        http_status=402,
        stream_started=False,
    )
    assert outcome is not None
    decision = classify_outcome(outcome)
    assert decision.action == "fallback"
    assert decision.reason == "rate_limited"
    assert decision.retry_delays == (2, 4, 8, 16, 30)
    assert decision.write_health is False

    # Even if a relay wraps OpenRouter's 402 in invalid_request_error, credit evidence clears the request.
    wrapped_decision = classify_outcome(replace(outcome, error_type="invalid_request_error"))
    assert wrapped_decision.action == "fallback"
    assert wrapped_decision.reason == "rate_limited"

    # End-to-end single-source recovery: sleeps ~2s (not 60s), retries, succeeds, and leaves persisted health clean.
    clock = [datetime(2026, 12, 4, 8, 0, tzinfo=timezone.utc)]
    mono = [0.0]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        mono[0] += seconds
        clock[0] += timedelta(seconds=seconds)

    service, store, adapter = _service(tmp_path, config)
    service.now = lambda: clock[0]
    service.recovery = RecoveryPolicy(
        now=lambda: clock[0],
        monotonic=lambda: mono[0],
        jitter=lambda low, _high: low,
        sleep=fake_sleep,
    )
    adapter.outcomes.extend(
        (
            outcome,
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=True,
                model_id="openai/gpt-6.2-sol",
                source_id=source.id,
                recovery_verified=True,
            ),
        )
    )
    resolved = asyncio.run(
        service.resolve_with_recovery(backend="vibey", model_id="openai/gpt-6.2-sol", request={})
    )
    assert resolved.source_id == source.id
    assert sleeps == [2.0]
    assert len(adapter.invocations) == 2
    assert store.load().sources[0].state.status == "standby"

    # If the 402 persists across the entire recovery window, the final error is recovery exhaustion (never invalid_request).
    sleeps.clear()
    adapter.invocations.clear()
    adapter.outcomes.extend(outcome for _ in range(10))
    with pytest.raises(ModelHubError) as exc:
        asyncio.run(
            service.resolve_with_recovery(backend="vibey", model_id="openai/gpt-6.2-sol", request={})
        )
    assert exc.value.code == RECOVERY_EXHAUSTED_CODE
    assert exc.value.status == 503
    assert exc.value.data == {"cause": "rate_limited"}
    assert sleeps == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    assert exc.value.turn_outcome is not None
    assert exc.value.turn_outcome.discriminator != "request_nonfallback"
    assert store.load().sources[0].state.status == "standby"


def test_openrouter_402_credit_cap_and_exhaustion_classify_for_fallback(tmp_path):
    primary = replace(
        _source("src_openrouter02", ("openai/gpt-6.2-sol",), vendor="openrouter"),
        protocol="openai_chat",
        base_url="https://openrouter.ai/api/v1",
    )
    backup = replace(
        _source("src_openai_backup", ("openai/gpt-6.2-sol",), vendor="openai"),
        protocol="openai_chat",
    )
    config = ModelHubConfig(sources=[primary, backup])
    config.agents["vibey"].mode = "hub"
    config.agents["vibey"].models = [ModelHubBackendModelConfig(id="openai/gpt-6.2-sol")]
    config.agents["vibey"].sources.order = [primary.id, backup.id]
    config.agents["vibey"].routes["openai/gpt-6.2-sol"] = ModelHubRouteConfig(
        hops=(
            ModelHubRouteHopConfig(primary.id, "openai/gpt-6.2-sol"),
            ModelHubRouteHopConfig(backup.id, "openai/gpt-6.2-sol"),
        )
    )

    cap_outcome = RawCallOutcome(
        kind=RawOutcomeKind.HTTP_ERROR,
        http_status=402,
        error_code=None,
        redacted_message="upstream returned HTTP 402",
        stream_started=False,
        model_id="openai/gpt-6.2-sol",
        source_id=primary.id,
        upstream_detail=(
            "This request requires more credits, or fewer max_tokens. "
            "You requested up to 64000 tokens, but can only afford 12345."
        ),
    )
    cap_decision = classify_outcome(cap_outcome)
    assert cap_decision.action == "fallback"
    assert cap_decision.reason == "request_refused"

    empty_outcome = replace(
        cap_outcome,
        upstream_detail="Insufficient credits. Add more using https://openrouter.ai/settings/credits",
    )
    empty_decision = classify_outcome(empty_outcome)
    assert empty_decision.action == "fallback"
    assert empty_decision.reason == "balance_exhausted"

    # Credit-cap 402 fails over to the backup hop without poisoning primary into needs_action.
    service, store, adapter = _service(tmp_path, config)
    adapter.outcomes.extend(
        (
            cap_outcome,
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=True,
                model_id="openai/gpt-6.2-sol",
                source_id=backup.id,
            ),
        )
    )
    resolved = asyncio.run(service.resolve(backend="vibey", model_id="openai/gpt-6.2-sol", request={}))
    assert resolved.source_id == backup.id
    assert store.load().sources[0].state.status == "standby"


def test_openrouter_vibey_launch_caps_max_output_tokens(tmp_path):
    from core.handlers.model_hub.resolver import (
        OPENROUTER_MAX_OUTPUT_TOKENS,
        is_openrouter_source,
        resolve_model_hub_turn,
    )
    from modules.agents.model_hub import ModelHubRuntimeRouter

    or_vendor = replace(
        _source("src_or_vendor", ("openai/gpt-6.2-sol", "small-model"), vendor="openrouter"),
        protocol="openai_chat",
        base_url="https://openrouter.ai/api/v1",
    )
    or_custom_url = replace(
        _source("src_or_url", ("openai/gpt-6.2-sol",), vendor="openai"),
        protocol="openai_chat",
        base_url="https://openrouter.ai/api/v1",
    )
    direct_openai = _source(
        "src_direct_openai",
        ("gpt-6.2-sol",),
        vendor="openai",
    )
    other_host = replace(
        _source("src_other_host", ("gpt-6.2-sol",), vendor="openai"),
        protocol="openai_chat",
        base_url="https://evil-openrouter.ai/v1",
    )

    assert is_openrouter_source(or_vendor) is True
    assert is_openrouter_source(or_custom_url) is True
    assert is_openrouter_source(direct_openai) is False
    assert is_openrouter_source(other_host) is False

    config = ModelHubConfig(sources=[or_vendor, direct_openai])
    config.agents["vibey"].mode = "hub"
    config.agents["vibey"].models = [
        ModelHubBackendModelConfig(id="openai/gpt-6.2-sol", context_window=400_000, max_output_tokens=128_000),
        ModelHubBackendModelConfig(id="small-model", context_window=64_000, max_output_tokens=4_096),
        ModelHubBackendModelConfig(id="gpt-6.2-sol", context_window=400_000, max_output_tokens=128_000),
    ]
    config.agents["vibey"].sources.order = [or_vendor.id, direct_openai.id]
    config.agents["vibey"].routes["openai/gpt-6.2-sol"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(or_vendor.id, "openai/gpt-6.2-sol"),)
    )
    config.agents["vibey"].routes["small-model"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(or_vendor.id, "small-model"),)
    )
    config.agents["vibey"].routes["gpt-6.2-sol"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(direct_openai.id, "gpt-6.2-sol"),)
    )
    service, _, _ = _service(tmp_path, config)
    runtime = ModelHubRuntimeRouter(service=service)

    or_launch = runtime._describe_launch(
        config, "vibey", "openai/gpt-6.2-sol", resolve_model_hub_turn(config, "vibey", "openai/gpt-6.2-sol")
    )
    assert or_launch.max_output_tokens == OPENROUTER_MAX_OUTPUT_TOKENS == 16_384

    small_launch = runtime._describe_launch(
        config, "vibey", "small-model", resolve_model_hub_turn(config, "vibey", "small-model")
    )
    assert small_launch.max_output_tokens == 4_096

    direct_launch = runtime._describe_launch(
        config, "vibey", "gpt-6.2-sol", resolve_model_hub_turn(config, "vibey", "gpt-6.2-sol")
    )
    assert direct_launch.max_output_tokens == 128_000
