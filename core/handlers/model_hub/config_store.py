"""Model Hub configuration store, fail-closed adapter, errors, and value objects."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Mapping, Optional, Protocol

from config import paths
from config.model_hub_snapshot import freeze_model_hub
from config.v2_config import (
    AGENT_CREDENTIAL_SECTIONS,
    ModelHubConfig,
    V2Config,
    config_recovery_refusal,
)
from core.services.settings import default_config

from .adapter import (
    ApiKeyModelsCheck,
    EngineEnsureResult,
    EngineHealth,
    EngineStatus,
    InvokeHandle,
    OAuthFlowState,
    RawCallOutcome,
    SignInRequired,
    SourceObservation,
)
from .classification import ResolutionDecision
from .balance import BalanceError
from .migration import MigrationConflictError
from .provenance import ExactHopBlocker, HopOrigin, TurnOutcomeProjectionInput
from .quota import SubscriptionQuotaError
from .resolver import BackendName


class ModelHubError(Exception):
    def __init__(
        self,
        code: str,
        *,
        status: int = 400,
        detail: Optional[str] = None,
        supply_state: Optional[Literal["waiting", "interrupted"]] = None,
        data: Optional[Mapping[str, Any]] = None,
        blockers: Iterable[ExactHopBlocker] = (),
        turn_outcome: TurnOutcomeProjectionInput | None = None,
        local_error_detail: str | None = None,
        origin: HopOrigin | None = None,
    ):
        detail_key = detail or f"modelHub.errors.{code}"
        super().__init__(detail_key)
        self.code = code
        self.status = status
        self.detail = detail_key
        self.supply_state = supply_state
        self.data = dict(data or {})
        self.blockers = tuple(blockers)
        self.turn_outcome = turn_outcome
        self.local_error_detail = local_error_detail
        # Only surfaced upstream responses carry an admitted, immutable origin.
        # Local refusals/exhaustion must not inherit the last attempted hop.
        self.origin = origin


def turn_refusal(error: BaseException | None) -> TurnOutcomeProjectionInput | None:
    """The turn outcome a Model Hub error refuses its turn with, if it is one.

    Such an error states its own cause, so text matching on its message can
    only misread it, for example a model id that happens to say ``oauth``.
    """

    return error.turn_outcome if isinstance(error, ModelHubError) else None


class CredentialCleanupUnsettledError(ModelHubError):
    def __init__(self):
        super().__init__("engine_down", status=503)


class EngineUnavailableError(RuntimeError):
    pass


class ModelHubConfigStore(Protocol):
    """Loads are shared read-only snapshots; writers must explicitly own their edits."""

    def load(self) -> ModelHubConfig: ...

    def save(self, config: ModelHubConfig) -> None: ...

    def mutate(self, mutator: Callable[[ModelHubConfig], bool]) -> None: ...


def _file_identity(path: Path) -> tuple | None:
    """What changes whenever the config file is replaced or rewritten: its path, inode and size, and its times."""

    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


class V2ModelHubConfigStore:
    """Model Hub's config, read from the shared config file and served from a snapshot (#2568).

    Reading the file parses the whole config, which grows with Sources,
    inventories and routes, and Model Hub reads it on every request. So the
    store keeps the last parse as a deeply read-only snapshot while the file is
    unchanged: a read costs one ``stat``, never a copy or parse. Writers clone
    their edit, or replace just the nodes they change. Any change to
    the file (a write through this store, another writer in this process, the UI
    process or the CLI) replaces or rewrites it, which changes its identity, and
    the next read parses again. A write through this store keeps what it
    committed as the snapshot, inside its own lock, so the reads after it parse
    nothing.
    """

    _NATIVE_AUTH_FIELDS = {
        "claude": ("auth_mode", "api_key", "base_url", "auth_mode_set"),
        "codex": ("auth_mode", "api_key", "base_url", "oauth_relay_marker"),
    }

    def __init__(self) -> None:
        self._snapshot_lock = threading.Lock()
        self._snapshot: tuple[tuple, ModelHubConfig] | None = None

    def native_auth_snapshot(self, backends: tuple[str, ...]) -> dict[str, dict]:
        try:
            config = V2Config.load()
        except FileNotFoundError:
            return {}
        return {
            backend: {
                name: getattr(getattr(config.agents, backend), name)
                for name in self._NATIVE_AUTH_FIELDS[backend]
            }
            for backend in backends if backend in self._NATIVE_AUTH_FIELDS
        }

    def save_takeover(
        self,
        model_hub: ModelHubConfig,
        expected: dict[str, dict],
        desired: dict[str, dict],
        *,
        expected_hub: tuple[dict, ...],
    ) -> None:
        from config.v2_config import config_file_lock, config_write_transaction

        self.ensure_writable()
        path = paths.get_config_path()
        with config_file_lock(path):
            with config_write_transaction(path) as config:
                if config.model_hub.to_payload() not in expected_hub:
                    raise MigrationConflictError
                for backend, values in desired.items():
                    target = getattr(config.agents, backend)
                    actual = {name: getattr(target, name) for name in values}
                    if actual not in (expected.get(backend), values):
                        raise MigrationConflictError
                    for name, value in values.items():
                        setattr(target, name, value)
                config.model_hub = ModelHubConfig.from_payload(model_hub.to_payload())
            self._seed(path, config.model_hub)

    def load(self) -> ModelHubConfig:
        path = paths.get_config_path()
        identity = _file_identity(path)
        with self._snapshot_lock:
            snapshot = self._snapshot
        if snapshot is not None and identity is not None and snapshot[0] == identity:
            return snapshot[1]
        fresh = self._read(path)
        return freeze_model_hub(default_config().model_hub) if fresh is None else fresh[1]

    def _read(self, path: Path) -> tuple[tuple, ModelHubConfig] | None:
        """Parse the file and keep the parse, when the file did not change while it was read."""

        before = _file_identity(path)
        try:
            model_hub = freeze_model_hub(V2Config.load().model_hub)
        except FileNotFoundError:
            return None
        if before is not None and _file_identity(path) == before:
            with self._snapshot_lock:
                self._snapshot = (before, model_hub)
        return (before or (), model_hub)

    def ensure_writable(self) -> None:
        try:
            config = V2Config.load()
        except FileNotFoundError:
            return
        # Hub writes also move Agent backend settings (native migration).
        if config_recovery_refusal(config, *AGENT_CREDENTIAL_SECTIONS) is not None:
            raise ModelHubError("config_recovery", status=409)

    def save(self, model_hub: ModelHubConfig) -> None:
        model_hub = ModelHubConfig.from_payload(model_hub.to_payload())
        self.ensure_writable()
        from config.v2_config import config_file_lock, update_config_fields

        path = paths.get_config_path()
        with config_file_lock(path):
            committed = update_config_fields(lambda cfg: setattr(cfg, "model_hub", model_hub), config_path=path)
            self._seed(path, committed.model_hub)

    def mutate(self, mutator: Callable[[ModelHubConfig], bool]) -> None:
        from config.v2_config import config_file_lock

        path = paths.get_config_path()
        with config_file_lock(path):
            config = V2Config.load()
            if mutator(config.model_hub):
                config.save()
                self._seed(path, config.model_hub)

    def _seed(self, path: Path, model_hub: ModelHubConfig) -> None:
        """Keep what a write just committed as the snapshot, without reading the file back.

        Called inside the write's config lock, so no other writer can have
        replaced the file since: its identity now names exactly this content. The
        section is settled the way a load settles it (the one repairing door).
        """

        identity = _file_identity(path)
        if identity is not None:
            settled = freeze_model_hub(ModelHubConfig.from_payload(model_hub.to_payload(), repairing=True))
            with self._snapshot_lock:
                self._snapshot = (identity, settled)

class UnavailableEngineAdapter:
    """Explicit fail-closed adapter for isolated callers and tests."""

    async def install(self) -> EngineStatus:
        return await self.status()

    async def recover_installation(self) -> EngineStatus:
        return await self.status()

    async def ensure_installed(
        self,
        *,
        force: bool = False,
        offline: bool = False,
    ) -> EngineEnsureResult:
        return EngineEnsureResult(status=await self.status(), changed=False)

    async def start(self) -> EngineStatus:
        raise EngineUnavailableError

    async def stop_runtime(self) -> EngineStatus:
        return await self.status()

    async def stop(self) -> None:
        return None

    async def status(self) -> EngineStatus:
        return EngineStatus(
            health=EngineHealth.NOT_INSTALLED,
            installed_version=None,
            verified=False,
            listen_host="127.0.0.1",
            listen_port=None,
            last_check_iso=None,
        )

    async def gateway_token(self) -> str:
        raise EngineUnavailableError

    async def provision_credential(
        self, vendor: str, protocol: str, secret: str, base_url: str | None,
        *, auth_scheme: str | None = None, on_reserved: Callable[[str], None] | None = None,
    ) -> str:
        raise EngineUnavailableError

    async def provision_oauth_credential(
        self,
        source_id: str,
        vendor: str,
        material: Mapping[str, object],
        *, on_reserved: Callable[[str], None] | None = None,
    ) -> str:
        raise EngineUnavailableError

    async def activate_oauth_credential(self, credential_ref: str) -> None:
        raise EngineUnavailableError

    async def validate_oauth_credential(self, credential_ref: str) -> None:
        raise EngineUnavailableError

    async def matches_api_key_credential(
        self, credential_ref: str, vendor: str, protocol: str,
        secret: str, base_url: str | None,
        *, auth_scheme: str | None = None,
    ) -> bool:
        raise EngineUnavailableError

    async def credential_auth_scheme(self, credential_ref: str) -> str | None:
        raise EngineUnavailableError

    def subscription_account_label(self, source_id: str, vendor: str, credential_ref: str) -> str | None:
        return None

    async def reset_card_account_key(self, source_id: str, vendor: str, credential_ref: str) -> str | None:
        return None

    async def use_reset_card(
        self,
        source_id: str,
        vendor: str,
        credential_ref: str,
        kind: str,
        request_id: str,
        expected_key: str,
        expected_count: int,
    ) -> dict[str, Any]:
        return {"statement": "no_card"}

    async def subscription_renewal_mark(
        self, source_id: str, vendor: str, credential_ref: str, identity: str, *, confirm: bool = False,
    ) -> bool:
        return False

    async def subscription_sign_in_required(self, bindings: Mapping[str, tuple[str, str]]) -> dict[str, SignInRequired]:
        return {}

    async def subscription_quota(self, source_id: str, vendor: str, credential_ref: str) -> dict[str, Any]:
        raise SubscriptionQuotaError("unavailable")

    async def recognize_relay(self, root: str) -> str | None:
        raise BalanceError("unavailable")

    async def api_key_balance(self, credential_ref: str, site: str, root: str) -> dict[str, Any]:
        raise BalanceError("unavailable")

    async def provision_transient_credential(
        self, vendor: str, secret: str, base_url: str | None,
        *, auth_scheme: str | None = None, on_reserved: Callable[[str], None] | None = None,
    ) -> str:
        raise EngineUnavailableError

    async def revoke_credential(self, credential_ref: str) -> None:
        raise EngineUnavailableError

    async def revoke_api_key_credential(self, credential_ref: str) -> None:
        raise EngineUnavailableError

    async def revoke_search_credential(self, credential_ref: str) -> None:
        raise EngineUnavailableError

    async def sync_sources(self, bindings) -> None:
        raise EngineUnavailableError

    async def discover_models(
        self,
        vendor: str,
        protocol: str,
        base_url: str | None,
        credential_ref: str,
        *,
        start_engine: bool = True,
    ):
        raise EngineUnavailableError

    async def check_api_key_models(
        self, vendor, protocol, base_url, *, secret=None, credential_ref=None, timeout,
    ) -> ApiKeyModelsCheck:
        raise EngineUnavailableError

    async def observe_source(
        self,
        vendor: str,
        base_url: str | None,
        credential_ref: str,
        protocol_order,
    ) -> SourceObservation:
        raise EngineUnavailableError

    async def start_oauth(self, source_id: str, vendor: str) -> OAuthFlowState:
        raise EngineUnavailableError

    async def oauth_status(self, flow_id: str) -> OAuthFlowState:
        raise EngineUnavailableError

    async def submit_oauth(self, flow_id: str, value: str) -> OAuthFlowState:
        raise EngineUnavailableError

    async def cancel_oauth(self, flow_id: str) -> None:
        raise EngineUnavailableError

    async def invoke(
        self,
        source_id: str,
        model_id: str,
        request: Mapping[str, Any],
        stream: bool,
        origin: str,
        *,
        on_admitted: Callable[[], None] | None = None,
    ) -> InvokeHandle:
        raise EngineUnavailableError


class _InvocationPlanChanged(Exception):
    """No transport was admitted; recompute the remaining effective route."""


class _InvocationUnsupported(_InvocationPlanChanged):
    """A request-specific transport limitation, not a Source health failure."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _RecoveryWindowClosed(Exception):
    """The request may finish its admitted inference, but cannot start another."""


@dataclass(frozen=True)
class ResolvedInvocation:
    backend: BackendName
    requested_model_id: str
    source_id: str
    source_label: str
    model_id: str
    handle: Optional[InvokeHandle]
    outcome: Optional[RawCallOutcome]
    supply_channel: Literal["native_cli", "hub"] = "hub"
    credential_ref: Optional[str] = None
    settlement_generation: Optional[int] = None
    verification_pending: Optional[str] = None
    origin: HopOrigin | None = None
    # The credential-free Source identity used by native opaque-history admission.
    # It never participates in wire or persisted origin projections.
    source_identity: str | None = None
    # Vibey: the catalog tools the request declared natively, which a served
    # response may prove ran (``vibey-hosted-tools.md`` §3.2).
    hosted_calls: frozenset[str] = frozenset()
    # This hop's request asked for the vendor's fast tier, so its served response
    # confirms or not that it ran fast (``docs/plans/fast-mode.md``).
    fast_requested: bool = False
    # A failed speculative Anthropic request says nothing about ordinary full-request Source health.
    thread_attempt: bool = False
    # Frozen at final transport admission, including inventory/alias revalidation.
    inventory_member: bool = True
    # Stream settlement must re-inspect the same tier, not the default member.
    routing_effort: str | None = None
    # A privately metered checkpoint owns no Source health or recovery settlement.
    background_checkpoint: bool = False


@dataclass(frozen=True)
class HandleSettlement:
    outcome: RawCallOutcome | None
    decision: ResolutionDecision | None
    turn_outcome: TurnOutcomeProjectionInput | None


HandleTerminationOrigin = Literal["downstream_cancel", "upstream_terminal", "local_delivery_failure"]


AttemptObserver = Callable[
    [
        str,
        str,
        Literal["native_cli", "hub"],
        bool,
        Optional[RawCallOutcome],
        Optional[ResolutionDecision],
        tuple[str, ...],
        tuple[str, ...],
        Optional[HopOrigin],
    ],
    None,
]


@dataclass(frozen=True)
class _DiscoveryRetry:
    identity: tuple
    failed_at: datetime
    delay: timedelta


__all__ = [
    "AttemptObserver",
    "CredentialCleanupUnsettledError",
    "EngineUnavailableError",
    "HandleSettlement",
    "HandleTerminationOrigin",
    "ModelHubConfigStore",
    "ModelHubError",
    "ResolvedInvocation",
    "UnavailableEngineAdapter",
    "V2ModelHubConfigStore",
    "_DiscoveryRetry",
    "_InvocationPlanChanged",
    "_InvocationUnsupported",
    "_RecoveryWindowClosed",
    "_file_identity",
    "turn_refusal",
]
