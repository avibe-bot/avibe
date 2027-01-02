"""Usage, quota, events, probing, provenance, discovery, and runtime/migration methods."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Collection, Final, Literal, Mapping, NamedTuple, Optional, Sequence, cast

from sqlalchemy import func, literal_column, select

from config.v2_config import (
    MODEL_HUB_BACKENDS,
    MODEL_HUB_NATIVE_BACKENDS,
    ModelHubBackendModelConfig,
    ModelHubConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
)
from core.os_errors import format_os_errno, local_error_detail, local_os_errno
from storage.models import MESSAGE_TURN_ID_SQL, agent_sessions, messages
from vibe.i18n import t as i18n_t

from .adapter import (
    EngineAdapter,
    EngineEnsureResult,
    EngineHealth,
    EngineStatus,
    InvokeCancelledError,
    InvokeHandle,
    RawCallOutcome,
    RawOutcomeKind,
    RuntimePlatformUnsupportedError,
    SignInRequired,
)
from .async_owner import await_owned_task, run_owned_in_thread
from .balance import BalanceError, BalanceSourceRef
from .classification import ResolutionDecision
from .config_store import (
    EngineUnavailableError,
    ModelHubError,
    V2ModelHubConfigStore,
    _DiscoveryRetry,
    _InvocationPlanChanged,
    _InvocationUnsupported,
)
from .events import EventAgent, EventReason
from .identifiers import (
    OPENCODE_PROVIDER_BY_NATIVE_PROTOCOL,
    canonical_model_id,
    normalized_model_id,
)
from .relay_families import relay_families
from .member_declarations import record_context, record_listing
from .migration import (
    MigrationConflictError,
    MigrationPausedError,
    MigrationCredentialsInvalidError,
    MigrationReauthorizationRequiredError,
    silent_projects,
)
from .migration_journal import TakeoverStateError
from .provenance import PROVENANCE_SETTLEMENT_WAIT_SECONDS
from .quota import QuotaSourceRef, SubscriptionQuotaError
from .request import ModelHubRequest
from .resolver import (
    BackendName,
    ModelHubTurnResolution,
    SourceRecoveryAnnotation,
    parse_model_hub_timestamp,
    resolve_model_hub_turn,
    source_after_cooldown_recovery,
)
from .retry import ENGINE_MISSING_RETRY_SECONDS, ENGINE_TRIES_APART_SECONDS, source_identity
from .source_probe import provider_response
from .stream_wire import ProtocolSSEState, ProtocolUsageReport
from .usage import ServiceCatalogEntry, SourceIdentity

# Keep the service logger name so log-level filters and caplog assertions stay identical.
logger = logging.getLogger("core.handlers.model_hub.service")


def _service():
    from . import service

    return service


def project_opencode_public_model(
    model: ModelHubBackendModelConfig,
) -> dict[str, Any]:
    """Project backend-owned metadata without upstream Route details."""

    if model.native_protocol not in OPENCODE_PROVIDER_BY_NATIVE_PROTOCOL:
        raise ValueError("OpenCode model native_protocol is invalid")
    identifier = model.id
    projected: dict[str, Any] = {
        "id": identifier,
        "name": model.display_name or identifier,
    }
    if model.context_window is not None or model.max_output_tokens is not None:
        # OpenCode requires both limits once either is present and validates the
        # whole config file on start, so one partial entry fails every launch.
        # It reads 0 as unknown: no overflow compaction for the context, and its
        # default cap for the output.
        projected["limit"] = {
            "context": model.context_window if model.context_window is not None else 0,
            "output": model.max_output_tokens if model.max_output_tokens is not None else 0,
        }
    modalities: dict[str, list[str]] = {}
    if model.input_modalities:
        modalities["input"] = list(model.input_modalities)
    if model.output_modalities:
        modalities["output"] = list(model.output_modalities)
    if modalities:
        projected["modalities"] = modalities
    if model.supports_tools is not None:
        projected["tool_call"] = model.supports_tools
    if model.supports_reasoning is False:
        projected["reasoning"] = False
    elif (
        model.supports_reasoning is True
        and model.native_protocol == "openai_responses"
    ):
        # Anthropic variants already express support. ``reasoning: true`` makes
        # that SDK add a budget-based option which overrides the selected effort.
        projected["reasoning"] = True
    variant_key = {
        "openai_responses": "reasoningEffort",
        "anthropic": "effort",
    }[model.native_protocol]
    variants = (
        {effort: {variant_key: effort} for effort in model.reasoning_efforts}
        if model.supports_reasoning is not False
        else {}
    )
    # Translate an explicitly declared Off variant, without inventing one or
    # changing the existing payloads of ordinary/custom effort values.
    if model.native_protocol == "anthropic" and "none" in variants:
        variants["none"] = {"thinking": {"type": "disabled"}}
    if variants:
        projected["variants"] = variants
    return projected


_QUOTA_PAUSE_REASONS: Final = frozenset({"quota_exhausted", "rate_limited"})
# The windows a whole account stops on; a model's own limit never pauses it.
_ACCOUNT_QUOTA_WINDOWS: Final = frozenset({"session", "weekly", "monthly"})


def _paused_for_quota(source: ModelHubSourceConfig, target: str, live: SourceRecoveryAnnotation | None) -> bool:
    """Only resume models paused for quota, never unrelated failures."""

    saved = source.state_for(target)
    if saved.status == "cooldown":
        return (saved.detail_key or "").rsplit(".", 1)[-1] in _QUOTA_PAUSE_REASONS
    return (
        saved.status in {"active", "standby"}
        and live is not None
        and live.retry_at is not None
        and live.reason in _QUOTA_PAUSE_REASONS
    )


def _quota_used_up(reading: Mapping[str, Any], now: datetime) -> bool:
    """Whether a current vendor reading still shows an account-wide window spent."""

    if reading.get("state") != "ok":
        return False
    for window in reading.get("windows") or ():
        if window.get("kind") not in _ACCOUNT_QUOTA_WINDOWS or window.get("used_pct", 0) < 100:
            continue
        resets_at = window.get("resets_at")
        try:
            if resets_at is None or parse_model_hub_timestamp(resets_at) > now:
                return True
        except ValueError:
            return True
    return False


class UserTestCall(NamedTuple):
    """One call a user asked for, as it settled (``ModelHubService._user_test_call``)."""

    source: ModelHubSourceConfig
    outcome: RawCallOutcome
    elapsed_ms: int


def _call_usage(outcome: RawCallOutcome | None, observed: ProtocolSSEState | None) -> ProtocolUsageReport | None:
    """The tokens one upstream call reported: its outcome's, else what was observed on the wire."""

    usage = outcome.usage if outcome is not None else None
    return observed.usage if usage is None and observed is not None else usage


def _background_discovery_period(source_id: str) -> timedelta:
    """A stable per-Source period within the jitter window around the interval.

    Sources listed together then drift apart instead of refreshing in lockstep,
    and a restart keeps each Source's phase.
    """

    fraction = int.from_bytes(hashlib.sha256(source_id.encode()).digest()[:8], "big") / 2**64
    svc = _service()
    return svc._BACKGROUND_DISCOVERY_INTERVAL * (
        1 - svc._BACKGROUND_DISCOVERY_JITTER + 2 * svc._BACKGROUND_DISCOVERY_JITTER * fraction
    )


def _project_opencode_public_models(
    config: ModelHubConfig,
    *,
    now: datetime,
    unavailable_source_ids: frozenset[str] = frozenset(),
) -> dict[str, dict[str, Any]]:
    agent = config.agents["opencode"]
    if agent.mode == "direct":
        return {}
    projected: dict[str, dict[str, Any]] = {}
    for model in agent.models:
        if model.native_protocol not in OPENCODE_PROVIDER_BY_NATIVE_PROTOCOL:
            raise ValueError("OpenCode model native_protocol is invalid")
        public_model = project_opencode_public_model(model)
        public_model["native_protocol"] = model.native_protocol
        projected[model.id] = public_model
    return projected


def load_opencode_public_models(
    config: ModelHubConfig | None = None,
) -> dict[str, dict[str, Any]]:
    """Return the credential-free OpenCode projection for local callers."""

    return _project_opencode_public_models(
        config if config is not None else V2ModelHubConfigStore().load(),
        now=datetime.now(timezone.utc),
    )


def _runtime_payload(status: EngineStatus, *, enabled: bool) -> dict:
    # The worker-produced status carries the effective manifest. This renderer
    # performs no filesystem work and never substitutes a packaged identity.
    return {
        "contract_version": _service().CONTRACT_VERSION,
        "enabled": enabled,
        "host_platform": status.host_platform or "unknown-platform",
        "manifest": dict(status.manifest) if status.manifest is not None else {
            "name": "cliproxyapi", "resolution": "unresolved", "assets": [],
        },
        "committed_release": status.committed_release,
        "running_release": status.running_release,
        "engine_lifecycle": dict(status.engine_lifecycle) if status.engine_lifecycle is not None else None,
        "status": {
            "installed_version": status.installed_version,
            "verified": status.verified,
            "listening": (
                {"host": status.listen_host, "port": status.listen_port}
                if status.listen_port is not None
                else None
            ),
            "health": status.health.value,
            "last_check": status.last_check_iso,
            "error_key": (
                status.error_key
                if status.health is EngineHealth.NOT_INSTALLED
                else None
            ),
            "error_reason": (
                status.error_reason
                if status.health in {EngineHealth.NOT_INSTALLED, EngineHealth.DOWN}
                else None
            ),
            "download_failure_cause": (
                status.download_failure_cause
                if status.health in {EngineHealth.NOT_INSTALLED, EngineHealth.DOWN}
                and status.download_failure_cause in {"offline", "disk_full", "other"}
                else None
            ),
            "download_progress": (
                dict(status.download_progress)
                if status.download_progress is not None
                else None
            ),
        },
    }


# How long a start waits for another installation of the engine: a crossing takes well under a second,
# a first download longer. After that the engine is prepared on demand, as after any other failure.
_INSTALL_WAITS_S = (0.25, 0.5, 1, 2, 4, 8, 15, 30)
# From a start that could not fetch the engine to the next attempt; the last one repeats until the net is back.
_FETCH_WAITS_S = (5, 10, 20, 40, 60, 120, 300)
# How often an import that stopped at a silent folder looks again, and how often it tries a login it cannot confirm.
_TAKEOVER_RETRY_S = 30
_TAKEOVER_LOGIN_TRIES = 3
_ABSENT_LOOK_S = 60


ENGINE_DOWNLOAD_FAILED = "model_hub_engine_archive_download_failed"
ENGINE_INSTALL_ALREADY_RUNNING = "model_hub_engine_install_already_running"


def _resume_cause(error: Exception) -> str:
    # The public error suppresses its engine exception. Never log either one's text.
    cause = error.__context__ if isinstance(error, ModelHubError) and error.__context__ is not None else error
    reason = getattr(cause, "reason", None) or (cause.args[0] if cause.args else None)
    if type(reason) is str and reason in {
        ENGINE_INSTALL_ALREADY_RUNNING, ENGINE_DOWNLOAD_FAILED,
        "engine_owner_busy", "engine_recovery_waiting_for_idle",
        "engine_recovery_pending", "engine_withdrawn", "engine_updating", "previous_engine_alive"}:
        return reason
    code = local_os_errno(cause)
    return type(cause).__name__ + (f":{code}" if code is not None else "")


def _is_disk_full_error(error: Exception) -> bool:
    from core.dependency_network import DISK_FULL_ERRNOS

    if isinstance(error, ModelHubError) and isinstance(error.data, Mapping):
        if error.data.get("download_failure_cause") == "disk_full":
            return True
    cause = error.__context__ if isinstance(error, ModelHubError) and error.__context__ is not None else error
    if getattr(cause, "download_failure_cause", None) == "disk_full":
        return True
    code = local_os_errno(cause)
    return isinstance(code, int) and code in DISK_FULL_ERRNOS


def _engine_down(exc: Exception, reason: Any) -> ModelHubError:
    """``engine_down`` with the given reason and the closed-list download failure cause; never the exception's text."""
    from core.dependency_network import DOWNLOAD_FAILURE_CAUSES, classify_download_failure_cause

    failure_cause = getattr(exc, "download_failure_cause", None)
    if not (isinstance(failure_cause, str) and failure_cause in DOWNLOAD_FAILURE_CAUSES):
        failure_cause = classify_download_failure_cause(os_errno=local_os_errno(exc))
    data: dict[str, Any] = {}
    if isinstance(reason, str) and reason:
        data["reason"] = reason
    if isinstance(failure_cause, str) and failure_cause in DOWNLOAD_FAILURE_CAUSES:
        data["download_failure_cause"] = failure_cause
    return ModelHubError(
        "engine_down",
        status=503,
        data=data or None,
        local_error_detail=local_error_detail(exc),
    )


async def ensure_runtime_dependency(
    adapter: EngineAdapter,
    *,
    force: bool = False,
    offline: bool = False,
) -> EngineEnsureResult:
    """Converge the pinned engine through a controller-owned adapter."""

    ensure = getattr(adapter, "ensure_installed", None)
    if not callable(ensure):
        raise ModelHubError("engine_down", status=503)
    try:
        return await ensure(force=force, offline=offline)
    except RuntimePlatformUnsupportedError:
        raise ModelHubError("runtime_platform_unsupported", status=422) from None
    except EngineUnavailableError as exc:
        raise _engine_down(exc, getattr(exc, "reason", None)) from None
    except ModelHubError:
        raise
    except Exception as exc:
        # Any other error names only an engine reason of ours.
        reason = getattr(exc, "reason", None)
        raise _engine_down(exc, reason if isinstance(reason, str) and reason.startswith("model_hub_engine_") else None) from None


def runtime_dependency_payload(
    result: EngineEnsureResult,
    *,
    enabled: bool,
) -> dict:
    payload = _runtime_payload(result.status, enabled=enabled)
    payload["changed"] = result.changed
    return payload



class _ModelHubUsageAndProbeMixin:
    """Usage, quota, probing, provenance, discovery, and runtime/migration methods."""

    def _runtime_status_after_demand(self, status: EngineStatus) -> EngineStatus:
        if self._engine_preparation_failed and status.health in {
            EngineHealth.NOT_INSTALLED,
            EngineHealth.NOT_STARTED,
        }:
            return replace(
                status,
                health=EngineHealth.DOWN,
                error_reason=self._engine_preparation_failure_reason or status.error_reason,
                download_failure_cause=self._engine_preparation_failure_cause or status.download_failure_cause,
            )
        return status

    async def reconcile_runtime_installation(self) -> EngineStatus | None:
        if self._runtime_install_reconciled:
            return None
        async with self._runtime_install_reconcile_lock:
            if self._runtime_install_reconciled:
                return None
            recover = getattr(self.adapter, "recover_installation", None)
            recovered = None
            if callable(recover):
                recovered = await self._engine_call(recover())
            self._runtime_install_reconciled = True
            return recovered if isinstance(recovered, EngineStatus) else None

    async def recover_runtime_intent(self) -> None:
        """Recover credential custody, then resume a runtime the user left enabled.

        Only custody recovery gates service readiness. Resuming may first
        download the engine, so it runs in the background, retired by `stop()`;
        every consumer prepares the engine on demand in the meantime.
        """

        try:
            await _service().recover_native_migration(self)
        except MigrationPausedError:
            # Its assistants stay closed, the journal holds them. Everything else starts without it.
            logger.warning("Model Hub import waits for a folder that cannot be read; its assistants stay closed until then")
            self._finish_takeover_later()
            return
        except (TakeoverStateError, OSError):
            # Unknown recovery state cannot authorize any native credential
            # writer or native launch. Controller recovery preserves this gate.
            self.migration_blocked_backends.update(MODEL_HUB_NATIVE_BACKENDS)
            raise ModelHubError("migration_item_conflict", status=409) from None
        if not self._runtime_resume_stopped:
            self._settle_absent_later()
            self._resume_runtime_later()

    def _settle_absent_later(self) -> None:
        self._absent_wake.set()  # One that sleeps looks at once.
        if not self._takeover_stopped.is_set() and (self._absent_task is None or self._absent_task.done()):
            self._absent_task = asyncio.create_task(self._settle_absent(), name="model-hub-takeover-absent")

    async def look_after_the_absent(self) -> None:
        """He wants to see what there is to import. What comes back with a project is listed together with it."""
        if self._absent_task is not None and not self._absent_task.done():
            try:
                await self._look_after_the_absent()
            except Exception:
                logger.debug("Model Hub could not look after an absent project before a scan", exc_info=True)

    async def _look_after_the_absent(self) -> bool:
        return await _service().settle_absent(
            self, mask_credential=_service()._mask_credential, validate_base_url=_service()._validated_base_url,
        )

    async def _settle_absent(self) -> None:
        """A project that was away during an import gets its own part once it is back. Nobody waits for it."""

        since, said = time.monotonic(), None
        while not self._takeover_stopped.is_set():
            self._absent_wake.clear()
            try:
                if not await self._look_after_the_absent():
                    return
            except Exception as exc:
                # He saves a file in this very moment, or the drive goes away again: the next look settles it.
                if repr(exc) != said:
                    said = repr(exc)
                    logger.warning("Model Hub could not look after a project that was away during an import", exc_info=True)
            try:
                # A network drive that sleeps should not be woken every minute for ever.
                often = time.monotonic() - since < 3600
                await asyncio.wait_for(self._absent_wake.wait(), timeout=_ABSENT_LOOK_S if often else 15 * _ABSENT_LOOK_S)
            except asyncio.TimeoutError:
                pass

    def _resume_runtime_later(self) -> None:
        self._runtime_resume_authorized = True
        task = self._runtime_resume_task
        if task is None or task.done():
            self._runtime_resume_task = asyncio.create_task(
                self._resume_runtime_intent(),
                name="model-hub-runtime-resume",
            )

    def _finish_takeover_later(self) -> None:
        if not self._takeover_stopped.is_set() and (self._takeover_task is None or self._takeover_task.done()):
            self._takeover_task = asyncio.create_task(self._finish_takeover(), name="model-hub-takeover-later")

    async def _finish_takeover(self) -> None:
        """Nobody has to press anything or start Avibe again once the folder is back."""

        from vibe.native_oauth_store import NativeOAuthError

        said, unconfirmed = None, 0
        while True:
            try:
                await asyncio.wait_for(self._takeover_stopped.wait(), timeout=_TAKEOVER_RETRY_S)
                return
            except asyncio.TimeoutError:
                pass
            try:
                await _service().recover_native_migration(self)
                break
            except MigrationPausedError:
                continue
            except Exception as exc:
                left = self._open_takeover()
                if left is None:
                    break  # It has been brought back, and says so once.
                # A dead login looks like a line that is down. Trying it waits for every running answer and holds up
                # new ones meanwhile, so it ends here; his own press or a new sign-in goes on from the journal.
                unconfirmed += isinstance(exc, ModelHubError) and any(
                    credential["kind"] == "oauth" and credential["source_id"] not in left.get("validated_source_ids", [])
                    for credential in left.get("credentials", [])
                )
                # Somebody changed what the journal holds, or a login: no later look mends that, and one at the
                # keychain may ask the person each time.
                if unconfirmed == _TAKEOVER_LOGIN_TRIES or isinstance(
                    exc, (TakeoverStateError, MigrationConflictError, NativeOAuthError),
                ):
                    logger.exception("Model Hub import cannot be finished; its assistants stay closed")
                    return
                # All else passes: an engine that is down, an assistant that runs outside of Avibe just now.
                if (error := (type(exc), str(exc))) != said:
                    logger.warning("Model Hub import is not finished yet and is tried again", exc_info=True)
                said = error
        logger.info("Model Hub import that waited for a folder is settled")
        self._settle_absent_later()
        self._resume_runtime_later()

    def _open_takeover(self) -> dict | None:
        try:
            return self.migration_journal.load()
        except (TakeoverStateError, OSError):
            return {}  # Unknown is not settled.

    async def _resume_runtime_intent(self) -> bool | None:
        waits = iter(_INSTALL_WAITS_S)
        while True:
            self._runtime_resume_retry_requested = False
            self._runtime_resume_failed = False
            self._runtime_resume_deferred = False
            try:
                await self.reconcile_runtime_installation()
                if not self.store.load().enabled:
                    return
                # Preparing may download the engine. Like every demand path, it
                # holds no lifecycle lock, so an explicit start or stop is served
                # meanwhile instead of after the download.
                await self._prepare_engine_for_demand(wait_for_resume=False)
                async with self._runtime_lifecycle_lock:
                    # An explicit stop clears the intent; `stop()` retires this
                    # resume. Either way it must not start the engine.
                    if self._runtime_resume_task is not asyncio.current_task():
                        return
                    if not self.store.load().enabled:
                        return
                    status = await self._engine_call(self.adapter.start())
                    self._runtime_resume_retry_requested = False
                    self._runtime_resume_failed = False
                    self._runtime_resume_deferred = (
                        getattr(status, "health", None) is EngineHealth.INSTALLING
                    )
                return getattr(status, "health", None) is EngineHealth.OK
            except Exception as exc:
                if (
                    self._runtime_resume_retry_requested
                    and not self._runtime_resume_stopped
                    and self._runtime_resume_task is asyncio.current_task()
                    and self.store.load().enabled
                ):
                    logger.info(
                        "Model Hub runtime resume retrying after startup dependency reconcile cause=%s", _resume_cause(exc)
                    )
                    continue
                # Another part of this start holds the installation for a moment. Giving up here
                # left the engine down until somebody asked for it.
                cause = _resume_cause(exc)
                if cause == ENGINE_INSTALL_ALREADY_RUNNING and (wait := next(waits, None)):
                    try:
                        await asyncio.wait_for(self._startup_wait_stopped.wait(), timeout=wait)
                    except asyncio.TimeoutError:
                        if not self._runtime_resume_stopped:
                            continue
                if self._runtime_resume_stopped or not self.store.load().enabled:
                    return  # The service stops, or the Model Hub was switched off meanwhile.
                if self._runtime_resume_task is asyncio.current_task():
                    self._runtime_resume_failed = True
                    if cause == ENGINE_DOWNLOAD_FAILED or _is_disk_full_error(exc):
                        self._resume_when_the_net_is_back()
                logger.error("Model Hub runtime resume failed; the engine is prepared on demand cause=%s", cause)
                return

    def _resume_when_the_net_is_back(self) -> None:
        """Nobody has to ask for the engine. Whoever does, or repairs it, is not held up by this."""

        wait = _FETCH_WAITS_S[min(self._runtime_fetch_failures, len(_FETCH_WAITS_S) - 1)]
        self._runtime_fetch_failures += 1
        self._resume_after(wait)
        logger.warning("Model Hub engine could not be fetched; trying again in %s s", wait)

    def _resume_after(self, wait: float) -> None:
        def resume() -> None:
            if self._runtime_resume_failed and not self._runtime_resume_stopped and self._runtime_resume_task.done():
                self._runtime_resume_task = asyncio.create_task(
                    self._resume_runtime_intent(),
                    name="model-hub-runtime-resume",
                )

        if self._runtime_resume_timer is not None:
            self._runtime_resume_timer.cancel()
        self._runtime_resume_timer = asyncio.get_running_loop().call_later(wait, resume)

    def _somebody_looks_at_the_download(self) -> None:
        """Then no five minutes from one attempt to the next: the rhythm of a message that waits."""

        timer = self._runtime_resume_timer
        if timer is not None and timer.when() - asyncio.get_running_loop().time() > ENGINE_MISSING_RETRY_SECONDS:
            self._resume_after(ENGINE_MISSING_RETRY_SECONDS)

    async def _ensure_runtime_dependency(
        self,
        *,
        force: bool = False,
        offline: bool = False,
    ) -> EngineEnsureResult:
        return await _service().ensure_runtime_dependency(
            self.adapter,
            force=force,
            offline=offline,
        )

    def start_background_discovery(self) -> None:
        """Keep Source inventories current until `stop()` retires the schedule."""

        task = self._background_discovery_task
        if task is not None and not task.done():
            return
        stopping = asyncio.Event()
        self._background_discovery_stop = stopping
        self._background_discovery_task = asyncio.create_task(
            self._background_discovery_loop(stopping),
            name="model-hub-background-discovery",
        )

    async def _background_discovery_loop(self, stopping: asyncio.Event) -> None:
        while True:
            try:
                await asyncio.wait_for(
                    stopping.wait(), _service()._BACKGROUND_DISCOVERY_TICK.total_seconds(),
                )
                return
            except asyncio.TimeoutError:
                pass
            if check := self._request_subscription_check():
                await asyncio.shield(check)
            if stopping.is_set():
                return
            await self._restore_readable_credentials_logged()
            await self._show_ended_sign_ins()
            await self._notify_expired_subscriptions_logged()
            await self._refresh_due_sources_logged()

    async def _restore_readable_credentials_logged(self) -> None:
        if not self.recovery.unreadable():
            return
        try:
            if await self.adapter.restore_readable_credentials():
                async with self._mutation_lock:
                    await self._sync_sources(await asyncio.to_thread(self.store.load))
            self.recovery.notify()  # A request that waits for another Source may use this one now.
        except Exception as exc:
            logger.warning("Model Hub left-out credential check failed: %s", type(exc).__name__)

    async def _notify_expired_subscriptions_logged(self) -> None:
        try:
            config = await asyncio.to_thread(self.store.load)
            if not config.enabled:
                return
            from .auth_expired_notices import deliver_expired_subscription_notices

            await deliver_expired_subscription_notices(config.sources, now=self.now())
        except Exception as exc:
            logger.warning("Model Hub expired sign-in notice failed: %s", type(exc).__name__)

    async def _refresh_due_sources_logged(self, *, max_age: timedelta | None = None) -> None:
        try:
            await self._refresh_due_sources(max_age=max_age)
        except Exception as exc:
            logger.warning(
                "Model Hub background discovery pass failed: %s", type(exc).__name__,
            )

    def request_inventory_refresh(self) -> None:
        """A viewer read Source inventory: list Sources older than 30 minutes.

        Fire-and-forget and coalesced into one pass. It runs only while the
        background schedule does, so it shares that schedule's backoff and
        shutdown and never starts work for a stopped runtime.
        """

        self._request_discovery_pass(max_age=_service()._VIEWED_DISCOVERY_AGE)

    def mark_stale_listing(self, source: ModelHubSourceConfig, model_id: str) -> None:
        """A Source refused a model it lists: have the schedule list it again soon (#2682).

        Only a mark: the schedule's own due rule lists the Source once its
        listing is older than ``_STALE_LISTING_AGE``, under its eligibility,
        backoff, in-flight exclusion and shutdown, and that listing drops each
        marked row if the identity that refused it still holds and the listing
        no longer names it either. A refusal is filed under the identity that
        gave it, so a turn still running on a replaced key or URL never
        displaces the current identity's refusals (#2777).
        """

        marks = self._stale_listings.setdefault(source.id, {})
        identity = source_identity(source)
        # Turns frozen on different executor models of one Source may each be refused.
        marks[identity] = marks.get(identity, frozenset()) | {model_id}
        self._request_discovery_pass(max_age=None)

    def _request_discovery_pass(self, *, max_age: timedelta | None) -> None:
        schedule = self._background_discovery_task
        stopping = self._background_discovery_stop
        if schedule is None or schedule.done() or stopping is None or stopping.is_set():
            return
        viewed = self._viewed_discovery_task
        if viewed is not None and not viewed.done():
            return
        self._viewed_discovery_task = asyncio.get_running_loop().create_task(
            self._refresh_due_sources_logged(max_age=max_age),
            name="model-hub-viewed-discovery",
        )

    async def _refresh_due_sources(self, *, max_age: timedelta | None = None) -> None:
        """Refresh, one at a time, each Source whose background listing is due.

        ``max_age`` tightens the period for a viewer's pass; backoff still holds.
        """

        config = self.store.load()
        if not config.enabled:
            # A stopped runtime is an explicit opt-out, and an OAuth listing
            # would start the engine.
            return
        sources = [
            source for source in config.sources
            if self._background_discovery_eligible(source)
        ]
        live_ids = {source.id for source in sources}
        for table in (self._background_discovery_checked, self._background_discovery_retries, self._stale_listings):
            for source_id in [item for item in table if item not in live_ids]:
                del table[source_id]
        now = self.now()
        due = sorted(
            (due_at, source.id)
            for source in sources
            if (due_at := self._background_discovery_due(source, now, max_age=max_age)) <= now
        )
        if max_age is None:
            self._background_discovery_caught_up = True
        for _due_at, source_id in due:
            stopping = self._background_discovery_stop
            if stopping is not None and stopping.is_set():
                return
            await self._refresh_source_in_background(source_id)

    @staticmethod
    def _background_discovery_eligible(source: ModelHubSourceConfig) -> bool:
        # A native Source holds no credential: its CLI answers for its own sign-in.
        return (
            (source.supply_channel == "native_cli" or bool(source.credential_ref))
            and source.state.detail_key not in _service()._UNDISCOVERABLE_SOURCE_DETAILS
        )

    def _background_listed_at(self, source: ModelHubSourceConfig) -> datetime | None:
        """The latest successful listing, persisted or process-local."""

        listed = [
            instant for instant in (
                parse_model_hub_timestamp(source.last_discovered_at)
                if source.last_discovered_at else None,
                self._background_discovery_checked.get(source.id),
            )
            if instant is not None
        ]
        return max(listed, default=None)

    def _background_discovery_retry(self, source: ModelHubSourceConfig) -> _DiscoveryRetry | None:
        retry = self._background_discovery_retries.get(source.id)
        if retry is None or retry.identity != source_identity(source):
            return None
        listed_at = self._background_listed_at(source)
        # Any later successful listing, including a manual refresh, resets backoff.
        return None if listed_at is not None and listed_at > retry.failed_at else retry

    def _background_discovery_due(
        self,
        source: ModelHubSourceConfig,
        now: datetime,
        *,
        max_age: timedelta | None = None,
    ) -> datetime:
        retry = self._background_discovery_retry(source)
        if retry is not None:
            return retry.failed_at + retry.delay
        listed_at = self._background_listed_at(source)
        if listed_at is None:
            return now
        period = _service()._background_discovery_period(source.id)
        if not self._background_discovery_caught_up:
            # The first pass catches up every Source past the nominal interval.
            period = min(period, _service()._BACKGROUND_DISCOVERY_INTERVAL)
        if max_age is not None:
            period = min(period, max_age)
        if source_identity(source) in self._stale_listings.get(source.id, {}):
            period = min(period, _service()._STALE_LISTING_AGE)
        return listed_at + period

    async def _refresh_source_in_background(self, source_id: str) -> None:
        """Add newly listed models without touching health or removing anything.

        A listing is not inference evidence, and removals move supply, so Source
        state, removals, and their guards stay with a manual `refresh_source`.
        A stale mark's models are the exception: each leaves if this listing no
        longer names it either, under the identity that refused it, and only
        when its removal moves no route.
        """

        if source_id in self._background_discovery_inflight:
            # The schedule and a viewer's pass never list one Source twice at once.
            return
        self._background_discovery_inflight.add(source_id)
        try:
            await self._refresh_listed_source_in_background(source_id)
        finally:
            self._background_discovery_inflight.discard(source_id)

    async def _refresh_listed_source_in_background(self, source_id: str) -> None:
        config = self.store.load()
        if not config.enabled:
            # Re-read per Source: a runtime stopped mid-pass is not listed again.
            return
        observed = next(
            (item for item in config.sources if item.id == source_id),
            None,
        )
        if observed is None or not self._background_discovery_eligible(observed):
            return
        if observed.supply_channel == "native_cli":
            try:
                await self._refresh_native_source(observed)
            except Exception as exc:
                self._record_background_discovery_failure(observed, exc)
            return
        basis = (source_identity(observed), observed.last_discovered_at)
        marked: frozenset[str] | None = None
        try:
            discovered = await asyncio.wait_for(
                self._discover(observed, start_engine=False),
                timeout=_service()._SOURCE_DISCOVERY_TIMEOUT_SECONDS,
            )
            async with self._mutation_lock:
                previous = self.store.load()
                current = next(
                    (item for item in previous.sources if item.id == source_id),
                    None,
                )
                if current is None or (
                    source_identity(current), current.last_discovered_at,
                ) != basis:
                    # The listing describes a Source another owner has changed
                    # since; the next tick lists the current one.
                    return
                # Read now, not at the start: a refusal that arrived while this
                # listing ran is answered by it.
                marks = self._stale_listings.get(source_id, {})
                for identity in [identity for identity in marks if identity != basis[0]]:
                    # The identity that refused these models is gone, and its refusals with it.
                    del marks[identity]
                marked = marks.get(basis[0])
                updated = self._clone_config(previous)
                source = self._source(updated, source_id)
                await run_owned_in_thread(record_listing, source, discovered)
                overrides = self._merge_discovered_models(source, discovered)
                await run_owned_in_thread(record_context, source, discovered)
                disowned = (marked or frozenset()) - {
                    canonical_model_id(model.id) for model in discovered
                }
                if disowned:
                    _service()._drop_discovered_models(source, disowned)
                if self._inventory_fingerprint(source) != self._inventory_fingerprint(current):
                    unavailable = await self._read_unavailable_native_sources(previous, required=True)
                    if not self._moves_supply(previous, updated, unavailable):
                        seeded_vibey = updated.vibey_supply_pending and self._seed_vibey(updated)
                        await self._commit_synced(previous, updated)
                        if seeded_vibey:
                            await self._announce_vibey_seed()
                        self._record_reasoning_tier_overrides(source, overrides)
                    else:
                        # A disowned row may leave on its own when the rest of
                        # this listing has to wait, each one whose own removal
                        # moves no route: one that guards a route is no reason
                        # to keep another that does not (#2777).
                        dropped = self._clone_config(previous)
                        leaving = False
                        for model_id in sorted(disowned):
                            trial = self._clone_config(dropped)
                            if _service()._drop_discovered_models(self._source(trial, source_id), {model_id}) and (
                                not self._moves_supply(previous, trial, unavailable)
                            ):
                                dropped, leaving = trial, True
                        if leaving:
                            await self._commit_synced(previous, dropped)
                        logger.info(
                            "Model Hub background discovery left a supply change "
                            "for Source %s to a manual refresh",
                            source_id,
                        )
        except Exception as exc:
            self._record_background_discovery_failure(observed, exc)
            return
        self._background_discovery_checked[source_id] = self.now()
        marks = self._stale_listings.get(source_id)
        if marks is None:
            return
        if marked is not None and marks.get(basis[0]) is marked:
            # This listing answered the mark; a later refusal marks again.
            del marks[basis[0]]
        if not marks:
            del self._stale_listings[source_id]

    def _moves_supply(self, previous: ModelHubConfig, updated: ModelHubConfig, unavailable: frozenset[str]) -> bool:
        """Whether an inventory change removes a route hop or interrupts supply, which only a manual refresh may."""

        return bool(
            self._inventory_removed_hops(previous, updated) or self._introduced_interruptions(previous, updated, unavailable)
        )

    def _record_background_discovery_failure(
        self,
        source: ModelHubSourceConfig,
        error: Exception,
    ) -> None:
        previous = self._background_discovery_retry(source)
        delay = (
            _service()._BACKGROUND_DISCOVERY_RETRY_BASE
            if previous is None
            else min(previous.delay * 2, _service()._BACKGROUND_DISCOVERY_RETRY_CAP)
        )
        self._background_discovery_retries[source.id] = _DiscoveryRetry(
            source_identity(source), self.now(), delay,
        )
        # Codes and type names only: engine and upstream errors may carry
        # upstream context.
        logger.warning(
            "Model Hub background discovery failed for Source %s (%s); retrying in %d minutes",
            source.id,
            error.code if isinstance(error, ModelHubError) else type(error).__name__,
            delay.total_seconds() // 60,
        )

    def usage_summary(
        self,
        *,
        days: Optional[int] = None,
        window: Optional[str] = None,
    ) -> dict:
        """Report metered token usage, labelled from current Source config.

        Config is what this method owns: which identities exist right now and what
        they are called. The join itself belongs to the ledger, because only the
        ledger knows how a row is keyed — the version of this method that looked a
        label up by `row["source_id"]` is what that rule looks like once it has
        leaked to a caller, and it silently dropped the label of every identity the
        key fold exists for.

        What it hands over is therefore the shape config actually has — Sources, each
        carrying the models listed under it — and not a flat map per key level. A
        metered model's identity is the pair, so a flat model map cannot say which
        Source an ID came from, and answers for one Source with another's models.
        """

        if window is not None and days is not None:
            raise ModelHubError("invalid_parameter", status=400)
        if window is not None and window not in _service().USAGE_WINDOW_KEYS:
            raise ModelHubError("invalid_parameter", status=400)

        config = self.store.load()
        identities = [
            SourceIdentity(
                source_id=source.id,
                label=source.display_name,
                model_ids=[model.id for model in source.models],
            )
            for source in config.sources
        ]
        identities.extend(SourceIdentity(source_id=source.id, label=source.display_name)
                          for source in _service().model_hub_builtin_sources())
        # The release's search services label and value service rows, as the price
        # table values model tokens; a row a later catalog dropped stays unpriced.
        service_catalog = [
            ServiceCatalogEntry(
                service_id=entry.search["service_id"],
                label=entry.label,
                usd_per_1k=float(entry.search["price"]["usd_per_1k"]),
                price_date=entry.search["price"]["as_of"],
            )
            for entry in _service().api_key_vendor_catalog()
            if entry.search is not None
        ]
        from vibe.model_hub_runtime.fetch_catalog import fetch_service_catalog
        known_services = {entry.service_id for entry in service_catalog}
        service_catalog.extend(
            ServiceCatalogEntry(entry["service_id"], entry["label"], float(entry["price"]["usd_per_1k"]), entry["price"]["as_of"])
            for entry in fetch_service_catalog() if entry["service_id"] not in known_services
        )
        now = self.now()
        prices = self.price_table()
        if window is not None:
            return self.usage.report(
                window=window, now=now, identities=identities, prices=prices, service_catalog=service_catalog
            )
        return self.usage.summary(
            days=_service().USAGE_DEFAULT_WINDOW_DAYS if days is None else days,
            now=now,
            identities=identities,
            prices=prices,
            service_catalog=service_catalog,
        )

    async def _fetch_subscription_quota(self, source_id: str, vendor: str, credential_ref: str) -> Mapping[str, Any]:
        reader = getattr(self.adapter, "subscription_quota", None)
        if not callable(reader):
            raise SubscriptionQuotaError("unavailable")
        try:
            return await reader(source_id, vendor, credential_ref)
        except SubscriptionQuotaError as error:
            if error.reason == "auth_expired":
                self._request_subscription_check()
            raise

    def _quota_sources_and_identities(self) -> tuple[list[QuotaSourceRef], list[SourceIdentity]]:
        config = self.store.load()
        refs: list[QuotaSourceRef] = []
        identities: list[SourceIdentity] = []
        for source in config.sources:
            if source.kind != "subscription" or source.supply_channel != "hub" or not source.credential_ref:
                continue
            payload = self._source_account_payload(
                {
                    "id": source.id,
                    "kind": source.kind,
                    "vendor": source.vendor,
                    "supply_channel": source.supply_channel,
                    "credential_ref": source.credential_ref,
                    "account_label": source.account_label,
                }
            )
            refs.append(
                QuotaSourceRef(
                    source_id=source.id,
                    vendor=source.vendor.strip().lower(),
                    credential_ref=source.credential_ref,
                    display_name=source.display_name,
                    account_label=payload.get("account_label"),
                    credential_generation=source.credential_generation,
                )
            )
            identities.append(
                SourceIdentity(
                    source_id=source.id,
                    label=source.display_name,
                    model_ids=[model.id for model in source.models],
                )
            )
        return refs, identities

    def _quota_sources(self) -> list[QuotaSourceRef]:
        refs, _identities = self._quota_sources_and_identities()
        return refs

    async def use_reset_card(self, source_id: object, payload: object) -> dict:
        """Use one reset card of the kind in ``payload`` on this Source's account.

        Reached only from the Web route, over the private controller route that
        carries it: deliberately not an operation of ``dispatch_model_hub_rpc``,
        so the `vibe` CLI and Agent tools cannot ask for it. The rules it keeps
        are in ``card_action``.
        """

        return await _service().card_action.use(self, source_id, payload)

    async def quota_summary(self, *, force: bool = False, wait: bool = True) -> dict:
        """Report each hub-held subscription's rate-limit windows.

        A report, like usage metering: resolution never reads it. The cache
        re-reads a Source at most every five minutes, or every thirty seconds
        when forced, and keeps the last good snapshot across failures.

        A forced read is the user's refresh, and it is the one place the report
        is acted on: an account paused for quota or rate is resumed unless the
        vendor's reading still shows the limit used up.

        ``wait=False`` is for the answer to a reset-card use: what is known now,
        without waiting for another account's reading.
        """

        if "_quota_sources" in self.__dict__:
            sources = await asyncio.to_thread(self._quota_sources)
            identities: Optional[list[SourceIdentity]] = None
        else:
            sources, identities = await asyncio.to_thread(self._quota_sources_and_identities)
        # A reset-card use whose outcome is unknown is answered only here, by the
        # user's own refresh: once that account's wait is over, its Sources get a
        # reading begun since (shared by concurrent refreshes, held back by a
        # vendor's rate-limit cooldown), and a recognised reading of the same
        # account lifts its lock. An earlier refresh reads as usual and leaves the
        # lock. A read that is not forced asks no vendor on a lock's behalf.
        unknown = await _service().card_action.unknown_floors(self) if force else {}
        summary = await self.quota.summary(sources, force=force, answering=unknown, wait=wait)
        if unknown:
            await _service().card_action.lift_unknown(self, sources)
        await _service().card_action.overlay(self, sources, summary)
        if force:
            await self._resume_accounts_with_quota(summary)
        try:
            summary["value"] = await asyncio.to_thread(
                self._quota_values, summary["sources"], identities=identities
            )
        except Exception:  # noqa: BLE001 - the valuation is optional; the windows are not
            logger.warning("Model Hub quota valuation failed", exc_info=True)
            for source in summary["sources"]:
                source.pop("value", None)
        return summary

    async def _recognize_relay(self, root: str) -> Optional[str]:
        reader = getattr(self.adapter, "recognize_relay", None)
        if not callable(reader):
            raise BalanceError("unavailable", host_wide=True)
        return await reader(root)

    async def _fetch_balance(self, ref: BalanceSourceRef, site: str, root: str) -> Mapping[str, Any]:
        reader = getattr(self.adapter, "api_key_balance", None)
        if not callable(reader):
            raise BalanceError("unavailable", host_wide=True)
        return await reader(ref.credential_ref, site, root)

    def _balance_sources(self) -> list[BalanceSourceRef]:
        from vibe.model_hub_runtime.api_key_vendors import official_api_key_base_url

        return [
            BalanceSourceRef(
                source_id=source.id,
                vendor=source.vendor.strip().lower(),
                display_name=source.display_name,
                credential_ref=source.credential_ref,
                credential_generation=source.credential_generation,
                base_url=source.base_url or official_api_key_base_url(source.vendor),
            )
            for source in self.store.load().sources
            if source.kind == "api_key" and source.supply_channel == "hub"
            and source.protocol != "search" and source.credential_ref
        ]

    async def balance_summary(self, *, force: bool = False) -> dict:
        """Report what is left on every API-key Source whose host tells its ordinary key.

        Kept apart from ``quota_summary`` on purpose: that report's forced read
        resumes paused Sources, and a balance must never do so.
        """

        return await self.balance.summary(await asyncio.to_thread(self._balance_sources), force=force)

    def exhausted_balance_sources(self) -> dict[str, Optional[str]]:
        """Sources with nothing left at their last reading, each with its reset time or None; asks no vendor."""

        return self.balance.exhausted_sources()

    def start_balance_readings(self) -> None:
        """Read each balance once an hour, so its fall can be told, until `stop()`."""

        if self._balance_task is None or self._balance_task.done():
            self._balance_task = asyncio.create_task(self._balance_loop(), name="model-hub-balance-readings")

    async def _balance_loop(self) -> None:
        while True:
            # A short tick, not an hour's sleep: a laptop that slept is read soon after it wakes.
            await asyncio.sleep(_service()._BALANCE_TICK.total_seconds())
            try:
                config = await asyncio.to_thread(self.store.load)
                if config.enabled:
                    await self.balance.sample(await asyncio.to_thread(self._balance_sources))
            except Exception as exc:  # noqa: BLE001 - the next tick tries again
                logger.warning("Model Hub balance reading failed: %s", type(exc).__name__)

    async def _resume_accounts_with_quota(self, summary: Mapping[str, Any]) -> None:
        """Lift the quota or rate pause of each account the vendor no longer reports as used up.

        The pause lasts until the reset time the vendor gave with its refusal and
        is never probed early, so a reset on the vendor's side is invisible until
        the user asks. Where the reading cannot be had, the next request asks the
        vendor instead: a refusal there pauses the account again with the
        vendor's own time. An expired sign-in and a read still running are left
        as they are.
        """

        pending = set(summary.get("pending") or ())
        readings = {
            reading["source_id"]: reading
            for reading in summary["sources"]
            if reading["source_id"] not in pending and reading["state"] != "auth_expired"
        }
        if not readings:
            return
        async with self._mutation_lock:
            config = await asyncio.to_thread(self.store.load)
            annotations = self.recovery.annotations(config)
            now = self.now()
            updated = config
            resumed: list[ModelHubSourceConfig] = []
            for source in config.sources:
                reading = readings.get(source.id)
                if (
                    reading is None
                    or source.supply_channel != "hub"
                    or _quota_used_up(reading, now)
                ):
                    continue
                targets = {
                    target for (sid, target), live in annotations.items()
                    if sid == source.id and _paused_for_quota(source, target, live)
                }
                if not targets:
                    continue
                # The same retirement a verified response makes, on the user's word.
                # Like it, the refresh outranks every attempt admitted before it:
                # a refusal the vendor gave before the reset must not pause the
                # account again when it settles afterwards.
                for target in targets:
                    self._model_fences[source.id, target] = self._mint_settlement_generation()
                    self._model_attempts[source.id, target] = self._model_fences[source.id, target], source_identity(source)
                    self.recovery.succeeded(source, target)
                resumed.append(source)
                if targets.intersection(source.model_states):
                    remaining = {key: value for key, value in source.model_states.items() if key not in targets}
                    updated = self._replace_source(updated, replace(source, model_states=remaining))
            if updated is not config:
                try:
                    await self._save_runtime_config(config, updated)
                except OSError:
                    # The live deadline is already retired; the policy remembers
                    # which saved pause must not be read back.
                    logger.warning("Could not persist Model Hub resumed state")
        for source in resumed:
            # The event log is read and rewritten on disk: off the loop, outside the lock.
            await asyncio.to_thread(
                self._record_event,
                agent="system", kind="recover", model_id=None, reason="recovery",
                to_source=source.id, to_label=source.display_name, now=now,
            )

    def _quota_values(
        self,
        sources: list[dict[str, Any]],
        *,
        identities: Optional[Sequence[SourceIdentity]] = None,
    ) -> dict[str, Any]:
        if identities is None:
            config = self.store.load()
            wanted = {source["source_id"] for source in sources}
            identities = [
                SourceIdentity(
                    source_id=source.id,
                    label=source.display_name,
                    model_ids=[model.id for model in source.models],
                )
                for source in config.sources
                if source.id in wanted
            ]
        prices = self.price_table()
        now = self.now()
        return _service().quota_values(
            sources,
            daily_costs=self.usage.daily_costs(
                days=_service().VALUE_WINDOW_DAYS,
                now=now,
                identities=identities,
                prices=prices,
            ),
            prices=prices,
            today=_service().local_usage_day(now),
        )

    def list_events(self, *, limit: int = 20, before: Optional[str] = None) -> list[dict]:
        events = self.events.list(limit=limit, before=before)
        for event in events:
            if event.get("severity") is None:
                event["severity"] = (
                    "action_required"
                    if event.get("kind") in {"needs_action", "supply_interrupted"}
                    else "info"
                )
        return events

    @staticmethod
    def _direct_mode_error() -> ModelHubError:
        return ModelHubError(
            "direct_mode",
            status=409,
            detail="models.hub.direct_mode",
        )

    @staticmethod
    def _chain_supply_state(chain: list[dict]) -> Literal["ok", "waiting", "interrupted"]:
        if any(item["runnable"] for item in chain):
            return "ok"
        if chain and all(
            item["health"] == "cooldown" and item["reason"] is None
            for item in chain
        ):
            return "waiting"
        return "interrupted"

    def _agent_chain(
        self,
        config: ModelHubConfig,
        backend: str,
        model_id: str,
        *,
        now: Optional[datetime] = None,
        unavailable_source_ids: Optional[frozenset[str]] = None,
        live_recovery: Mapping[tuple[str, str], SourceRecoveryAnnotation] | None = None,
    ) -> dict:
        agent = self._agent(config, backend)
        if agent.mode == "direct":
            raise self._direct_mode_error()
        observed_at = now or self.now()
        unavailable = (
            unavailable_source_ids
            if unavailable_source_ids is not None
            else self._unavailable_native_sources(
                config,
                cast(BackendName, backend),
            )
        )
        resolution = resolve_model_hub_turn(
            config,
            cast(BackendName, backend),
            model_id,
            now=observed_at,
            unavailable_source_ids=unavailable,
            live_recovery=live_recovery if live_recovery is not None else self.recovery_annotations(config),
        )
        chain: list[dict] = []
        for inspection in resolution.inspected_hops:
            source = inspection.source
            if source is None:
                chain.append(
                    {
                        "source_id": inspection.source_id,
                        "model_id": inspection.model_id,
                        "channel": "hub",
                        "health": "error",
                        "runnable": False,
                        "reason": inspection.reason,
                        "retry_at": None,
                    }
                )
                continue
            status = source.state_for(inspection.model_id).status
            health = (
                "backoff" if inspection.backoff
                else "cooldown" if inspection.cooldown
                else "healthy"
                if status in {"active", "standby", "cooldown"}
                else status
            )
            refused = self._refused_efforts(source, inspection.model_id, observed_at)
            chain.append(
                {
                    "source_id": source.id,
                    "model_id": inspection.relay_selector.base if inspection.relay_selector else inspection.model_id,
                    "channel": source.supply_channel,
                    "health": health,
                    "runnable": inspection.runnable,
                    "reason": inspection.reason,
                    "retry_at": inspection.retry_at,
                    **({"recovery": inspection.recovery} if inspection.recovery is not None else {}),
                    **({"refused_efforts": refused} if refused else {}),
                }
            )
        current = next(
            (
                {"source_id": item["source_id"], "model_id": item["model_id"]}
                for item in chain
                if item["runnable"]
            ),
            None,
        )
        # Editing needs all eligible Sources, including ones outside the current chain.
        # Health is inspected on the default member; the editor round-trips the selector.
        family_members = {
            source.id: list(family.members.values()) for source in config.sources
            if self._eligible_for_agent(source, backend)
            and (family := relay_families(source, backend).get(resolution.requested_model)) is not None
        }
        return {
            **({"relay_family_members": family_members} if family_members else {}),
            "contract_version": _service().AGENT_CHAIN_CONTRACT_VERSION,
            "backend": backend,
            "model_id": resolution.requested_model or model_id,
            "manual_override": resolution.manual_override.public_payload() if resolution.manual_override is not None else None,
            **({"route_reason": "set_aside"} if resolution.route_reason == "set_aside" else {}),
            "route_origin": resolution.route_origin,
            "chain": chain,
            "current": current,
            "supply_state": (
                "ok" if resolution.candidate_hops
                else "waiting" if resolution.supply_status == "waiting"
                else "interrupted"
            ),
        }

    def _refused_efforts(self, source: ModelHubSourceConfig, model_id: str, now: datetime) -> list[dict]:
        """The efforts this hop currently refuses, as routing reads the evidence."""

        evidence = self.hosted_evidence()
        refused = [
            record
            for record in self.capability_evidence.for_hop(source.id, model_id)
            if record.feature.kind == "effort" and evidence.refusal(source, model_id, record.feature) is record
        ]
        return [
            {
                "effort": record.feature.name,
                "basis": "observed",
                "observed_at": record.payload()["observed_at"],
                "detail": record.detail,
            }
            for record in sorted(refused, key=lambda item: (item.observed_at, item.feature.name))
        ]

    async def _managed_recovery_route(
        self, backend: str, model_id: str | None, *, effort: str | None = None,
    ) -> ModelHubTurnResolution | None:
        if backend not in MODEL_HUB_BACKENDS or not model_id:
            return None
        config = await asyncio.to_thread(self.store.load)
        agent = self._agent(config, backend)
        if agent.mode == "direct":
            return None
        requested_model = self._menu_model_for_selection(agent, model_id.strip())
        resolved_backend = cast(BackendName, backend)
        unavailable_source_ids = await self._read_unavailable_native_sources(config, resolved_backend)
        return resolve_model_hub_turn(
            config, resolved_backend, requested_model, now=self.now(), unavailable_source_ids=unavailable_source_ids,
            live_recovery=self.recovery_annotations(config), reasoning_effort=effort,
        )

    async def held_notice_route(self, backend: str, model_id: str | None) -> tuple[str, str] | None:
        """Return the exact managed route only when notices must wait for recovery."""
        route = await self._managed_recovery_route(backend, model_id)
        if route is not None and (
            any(hop.temporary_blocker or hop.recovery == "eligible" for hop in route.inspected_hops)
            and not any(hop.runnable and hop.recovery is None for hop in route.inspected_hops)
        ):
            return route.backend, route.requested_model
        return None

    async def models_well_at(self, source_id: str, backend: str, model_id: str) -> set[str]:
        """The models this route asks at this Source that nobody has been refused since they last answered."""
        route = await self._managed_recovery_route(backend, model_id)
        return {
            hop.model_id for hop in (route.inspected_hops if route else ())
            if hop.source_id == source_id and hop.model_id and hop.runnable and hop.recovery is None
        }

    async def route_waits_for_recovery(self, backend: str, model_id: str | None) -> bool:
        """Half-open eligibility is not permission to send an ordinary failure notice."""
        return await self.held_notice_route(backend, model_id) is not None

    async def held_trial_matches_route(
        self, backend: str, model_id: str | None, *, route: tuple[str, str],
    ) -> bool:
        resolved = await self._managed_recovery_route(backend, model_id)
        return resolved is not None and (resolved.backend, resolved.requested_model) == route

    async def route_that_serves(self, backend: str, model_id: str, *, effort: str | None = None) -> tuple[str, str] | None:
        """The route a chat with this model would take now, by the name the Hub knows it under, if it can serve."""
        from config.v2_config import is_model_hub_enabled

        # An engine that is switched off in Models starts again for the next message. The operator's switch lets nothing through.
        if not is_model_hub_enabled():
            return None
        try:
            route = await self._managed_recovery_route(backend, model_id, effort=effort)
        except Exception:
            return None
        return (route.backend, route.requested_model) if route and any(hop.runnable for hop in route.inspected_hops) else None

    async def supplies_itself(self, backend: str) -> bool:
        """Whether the backend runs on its own sign-in, past the Model Hub."""
        config = await asyncio.to_thread(self.store.load)
        return backend in MODEL_HUB_BACKENDS and self._agent(config, cast(BackendName, backend)).mode == "direct"

    async def try_away_route_now(self, backend: str, model_id: str, *, effort: str | None = None) -> None:
        """A person's press: the Sources of this route that rest because they were away may be asked at once, by one request."""
        route = await self._managed_recovery_route(backend, model_id, effort=effort)
        for hop in route.inspected_hops if route else ():
            if hop.source is not None and hop.model_id is not None and hop.temporary_blocker:
                self.recovery.end_away_rest(hop.source, hop.model_id)

    async def route_eligible_for_held_trial(
        self, backend: str, model_id: str, *, quota_cut: dict | None = None, effort: str | None = None,
    ) -> bool | Callable[[dict | None], bool]:
        """True for an open route; on a terminal route only due quota cuts share its FIFO."""
        try:
            route = await self._managed_recovery_route(backend, model_id, effort=effort)
            if not route or not route.inspected_hops:
                return False
            if any(hop.runnable for hop in route.inspected_hops):
                return True
            if not quota_cut or not all(
                hop.source and hop.model_id and hop.source.state_for(hop.model_id).status == "needs_action"
                for hop in route.inspected_hops
            ):
                return False
            ids = {hop.source_id for hop in route.inspected_hops}
            now = self.now()

            def due(cut):
                return bool(cut and cut.get("source_id") in ids and (
                    not cut.get("reset_at") or parse_model_hub_timestamp(cut["reset_at"]) <= now
                ))

            if not due(quota_cut):
                return False
            await asyncio.to_thread(self._ensure_config_writable)
            return due if (await self.adapter.status()).health is EngineHealth.OK else False
        except Exception:
            return False

    async def read_agent_chain(self, backend: str, model_id: object, *, preview: object = ...) -> dict:
        if preview is not ...:
            config = self._preview_config(backend, model_id, preview)
        else:
            config = self._chain_config(backend, model_id)
        unavailable = await self._read_unavailable_native_sources(config, backend)
        return self._agent_chain(
            config, backend, model_id, unavailable_source_ids=unavailable,
            live_recovery=self.recovery.annotations(config) if preview is ... else None,
        )

    def _chain_config(self, backend: str, model_id: object) -> ModelHubConfig:
        if backend not in MODEL_HUB_BACKENDS or not isinstance(model_id, str) or not model_id:
            raise ModelHubError("mapping_target_unavailable", status=409)
        config = self.store.load()
        if self._agent(config, backend).mode == "direct":
            raise self._direct_mode_error()
        return config

    def agent_chain(self, backend: str, model_id: object) -> dict:
        config = self._chain_config(backend, model_id)
        return self._agent_chain(config, backend, model_id, live_recovery=self.recovery.annotations(config))

    async def bot_supply(self) -> list[dict]:
        from .bot_supply import read_bot_supply

        return await asyncio.to_thread(
            read_bot_supply, self, self.recovery.inspection_snapshot(), self.exhausted_balance_sources(),
        )

    async def read_agent_chains(self, backend: str) -> list[dict]:
        config = self._chains_config(backend)
        return self._agent_chains(config, backend, await self._read_unavailable_native_sources(config, backend))

    def agent_chains(self, backend: str) -> list[dict]:
        config = self._chains_config(backend)
        return self._agent_chains(config, backend, self._unavailable_native_sources(config, cast(BackendName, backend)))

    def _chains_config(self, backend: str) -> ModelHubConfig:
        if backend not in MODEL_HUB_BACKENDS:
            raise ModelHubError("mapping_target_unavailable", status=409)
        config = self.store.load()
        agent = self._agent(config, backend)
        if agent.mode == "direct":
            raise self._direct_mode_error()
        return config

    def _agent_chains(self, config: ModelHubConfig, backend: str, unavailable_source_ids: frozenset[str]) -> list[dict]:
        agent = self._agent(config, backend)
        requested_model = self._requested_model(agent)
        observed_at = self.now()
        live_recovery = self.recovery.annotations(config)
        hidden = self._hidden_retired_model_ids(agent) - {requested_model}
        return [
            self._agent_chain(
                config,
                backend,
                model_id,
                now=observed_at,
                unavailable_source_ids=unavailable_source_ids,
                live_recovery=live_recovery,
            )
            # The overview is a picker surface; routing keeps every persisted row.
            for model_id in self._agent_model_ids(agent, requested_model)
            if model_id not in hidden
        ]

    def opencode_public_models(self) -> dict[str, dict[str, Any]]:
        """Return the safe public projection owned by persisted Hub config."""

        config = self.store.load()
        # OpenCode never consumes a native CLI Source.
        return _project_opencode_public_models(config, now=self.now())

    @staticmethod
    def _probe_request(
        source: ModelHubSourceConfig,
        model_id: str,
        backend: str,
        *,
        output_tokens: int = 1,
        source_probe: bool = False,
    ) -> ModelHubRequest:
        # A probe enters the same translation seam as a live backend turn, so
        # its payload must be shaped in the backend's client protocol.
        request_protocol = _service()._FIXED_BACKEND_PROTOCOLS.get(backend, source.protocol)
        if request_protocol == "anthropic":
            payload = {
                "model": model_id,
                "max_tokens": output_tokens,
                "messages": [{"role": "user", "content": "ping"}],
            }
        elif request_protocol == "openai_responses":
            payload = {
                "model": model_id,
                "max_output_tokens": output_tokens,
                "input": "ping",
            }
        elif request_protocol == "google":
            payload = {
                "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
                "generationConfig": {"maxOutputTokens": output_tokens},
            }
        else:
            payload = {
                "model": model_id,
                "max_tokens": output_tokens,
                "messages": [{"role": "user", "content": "ping"}],
            }
        return ModelHubRequest(payload, protocol=request_protocol, source_probe=source_probe)

    async def probe_source(self, source_id: str, payload: object, *, language: str = "en") -> dict:
        """Test one listed model on a saved Hub Source, independently of Agent route/health."""
        if not isinstance(payload, dict) or set(payload) != {"model"}:
            raise ModelHubError("discovery_failed")
        model_id = payload["model"]
        # This selects an existing inventory identity, not a newly admitted ID.
        # Legacy persisted IDs retain their load-time spelling.
        if not isinstance(model_id, str) or not model_id.strip():
            raise ModelHubError("discovery_failed")
        model_id = normalized_model_id(model_id)

        def selected(config: ModelHubConfig) -> ModelHubSourceConfig:
            source = self._source(config, source_id)
            if (
                source.kind not in {"api_key", "subscription"}
                or source.supply_channel != "hub"
                or source.protocol == "search"
                or not source.credential_ref
                or not any(model.id == model_id and not model.retired for model in source.models)
            ):
                raise ModelHubError("mapping_target_unavailable", status=409)
            # Saved-Source tests are buffered and speak the Source protocol.
            # Check both initial selection and the locked post-prepare snapshot.
            reason = _service()._google_admission_skip_reason(source.protocol, source.protocol, model_id, False)
            if reason is not None:
                raise ModelHubError(reason, status=422)
            return source

        async def drain(handle: InvokeHandle) -> None:
            if handle.stream is not None:
                async for _chunk in handle.stream:
                    pass

        started = _service().time.monotonic()
        try:
            source, outcome, elapsed_ms = await self._user_test_call(
                source_id,
                model_id,
                selected,
                # OpenCode respects the explicitly selected Source protocol for both credential kinds.
                lambda source: self._probe_request(source, model_id, "opencode", output_tokens=128, source_probe=True),
                stream=False,
                origin="opencode",
                consume=drain,
                timeout=_service()._SOURCE_PROBE_TIMEOUT_SECONDS,
                language=language,
            )
        except ModelHubError as exc:
            if exc.code in {"engine_down", "engine_withdrawn"}:
                # Keep the existing request-level refusal; this was not a model failure.
                exc.data["provider_response"] = {
                    "reached": False, "http_status": None, "stage": "engine", "error_type": None,
                    "error_message": None, "reply_excerpt": None, "body": None, "body_format": None, "truncated": False,
                    "local_error": exc.local_error_detail or i18n_t("modelHub.errors.engine_down", language),
                    "elapsed_ms": max(0, round((_service().time.monotonic() - started) * 1000)),
                }
            raise
        succeeded = self._verified_source_test(outcome, source.id, model_id)
        return {
            "source_id": source.id,
            "model_id": model_id,
            "protocol": source.protocol,
            "reachable": succeeded,
            "latency_ms": elapsed_ms,
            "provider_response": provider_response(outcome, elapsed_ms, language, source.display_name),
            "error": None if succeeded else self._test_call_failure(outcome),
        }

    @classmethod
    def _verified_source_test(cls, outcome: RawCallOutcome, source_id: str, model_id: str) -> bool:
        return cls._verified_recovery_outcome(outcome) and (outcome.source_id, outcome.model_id) == (source_id, model_id)

    def _test_call_failure(self, outcome: RawCallOutcome) -> str:
        """A failed user test call's detail key, for display only: it blocks nothing and changes no route state."""

        decision = _service().classify_outcome(outcome)
        if decision.action == "refresh":
            decision = ResolutionDecision("fallback", reason="credential_revoked")
        return self._probe_failure(outcome, decision, recovery_managed=False)[0]

    async def _user_test_call(
        self,
        source_id: str,
        model_id: str,
        selected: Callable[[ModelHubConfig], ModelHubSourceConfig],
        request: Callable[[ModelHubSourceConfig], ModelHubRequest],
        *,
        stream: bool,
        origin: str,
        consume: Callable[[InvokeHandle], Awaitable[None]],
        timeout: float,
        language: str = "en",
    ) -> UserTestCall:
        """One call a user asked for, on exactly this Source and model: no Agent route, no failover.

        ``selected`` re-checks the Source on every snapshot it is invoked from,
        and ``consume`` reads the opened call. The call is settled whatever
        happens: a success counts as the retry a cooldown waits for and verifies
        the credential, a failure changes no route state, and the call is
        metered. Returns the Source as invoked, its outcome, its latency, and
        whether this call retired the Source's pending verification itself.
        """

        handle = None
        outcome = None
        source = None
        admitted_at = None
        attempt_generation = _service().PRE_ATTEMPT_SETTLEMENT_GENERATION
        cancelled_observed: ProtocolSSEState | None = None

        async def invoke_selected() -> None:
            nonlocal source, handle, outcome, admitted_at, attempt_generation, cancelled_observed
            # Bound local waiting too, but never call it a model failure before
            # the adapter has actually admitted this Source/model invocation.
            async with self._mutation_lock:
                selected(await asyncio.to_thread(self.store.load))
            while True:
                await self._prepare_engine_for_demand()
                await self._mutation_lock.acquire()
                held = True

                def release_owner() -> None:
                    nonlocal held
                    if held:
                        held = False
                        self._mutation_lock.release()

                def admitted() -> None:
                    nonlocal admitted_at, attempt_generation
                    admitted_at = _service().time.monotonic()
                    # Ordered at admission but not reserved: a failed test must
                    # not displace another attempt's verdict, while a successful
                    # one supersedes attempts admitted before it.
                    # Fence older Tests without displacing real in-flight inference on a failed Test.
                    attempt_generation = self._mint_settlement_generation()
                    self._latest_manual_test[source.id] = attempt_generation
                    release_owner()

                try:
                    source = ModelHubSourceConfig.from_payload(
                        selected(await asyncio.to_thread(self.store.load)).to_payload(),
                    )
                    if not self._engine_synced:
                        continue
                    # No Agent resolver is involved: the adapter binds this exact Source.
                    try:
                        handle = await self._engine_call(self.adapter.invoke(
                            source.id,
                            model_id,
                            request(source),
                            stream,
                            origin,
                            on_admitted=admitted,
                        ))
                    except InvokeCancelledError as cancelled_early:
                        # Cancelled after admission, before a handle (a timeout
                        # included): the wire facts already observed are billed,
                        # so they are still metered. Raised on as a plain
                        # cancellation, which the deadline below reads as its own
                        # timeout and any other canceller as theirs.
                        cancelled_observed = cancelled_early.observed
                        raise asyncio.CancelledError() from None
                    break
                finally:
                    release_owner()
            if admitted_at is None:
                early = await handle.outcome() if getattr(handle, "outcome_available", False) else None
                raise ModelHubError(
                    "engine_down", status=503, local_error_detail=format_os_errno(early.os_errno) if early else None,
                )
            await consume(handle)
            outcome = await self._engine_call(handle.outcome())

        async def settle_attempt() -> None:
            nonlocal outcome
            display = getattr(handle, "probe_display", None) if outcome is not None else None
            try:
                if source is not None and outcome is not None:
                    # The explicit test is the retry a cooldown waits for.
                    if self._verified_source_test(outcome, source.id, model_id):
                        await self._record_recovery_success(
                            source.id, attempt_generation, backend="system", model_id=model_id,
                            tested_source=source,
                        )
            finally:
                try:
                    if handle is not None and display is None:
                        await handle.close_stream()
                finally:
                    try:
                        if handle is not None or cancelled_observed is not None:
                            await self._meter_call(
                                source_id=source_id, model_id=model_id, outcome=outcome,
                                observed=handle.observed if handle is not None else cancelled_observed,
                            )
                        if display is not None:
                            # The wire verdict, elapsed time, verification and billed usage
                            # are final before reading the private display spool.
                            outcome = replace(outcome, probe_text=await display())
                    finally:
                        if display is not None:
                            await handle.close_stream()

        try:
            await asyncio.wait_for(invoke_selected(), timeout=timeout)
        except asyncio.TimeoutError:
            if admitted_at is None:
                raise ModelHubError(
                    "engine_down", status=503, local_error_detail=i18n_t("modelHub.errors.source_timeout", language),
                ) from None
            outcome = RawCallOutcome(
                kind=RawOutcomeKind.TIMEOUT,
                http_status=None,
                error_code=None,
                redacted_message=None,
                stream_started=False,
                model_id=model_id,
                source_id=source_id,
            )
        finally:
            elapsed_ms = max(0, round((_service().time.monotonic() - admitted_at) * 1000)) if admitted_at is not None else 0
            # A known outcome belongs to the attempt even if its caller leaves.
            # Drain finite settlement before propagating caller cancellation.
            settlement_task = asyncio.create_task(settle_attempt())
            try:
                await _service().asyncio.shield(settlement_task)
            except asyncio.CancelledError as cancelled:
                try:
                    await await_owned_task(settlement_task)
                except BaseException:
                    # Cancellation owns the response, not resource settlement.
                    pass
                raise cancelled
        assert source is not None and outcome is not None
        return UserTestCall(source, outcome, elapsed_ms)

    @staticmethod
    def _probe_failure(
        outcome: RawCallOutcome,
        decision: ResolutionDecision,
        *,
        recovery_managed: bool,
    ) -> tuple[str, Optional[EventReason]]:
        if decision.reason in {"request_refused", "model_unavailable"}:
            return "models.probe.request_refused", None
        if decision.action == "surface":
            return "models.source.error.unclassified", None
        if outcome.kind == RawOutcomeKind.NETWORK_ERROR:
            return (
                "models.source.backoff.connection_failed" if recovery_managed else "models.source.cooldown.network",
                "network",
            )
        if outcome.kind == RawOutcomeKind.TIMEOUT:
            return (
                "models.source.backoff.connection_failed" if recovery_managed else "models.source.cooldown.timeout",
                "network",
            )
        if decision.reason in {
            "credential_expired",
            "credential_revoked",
        }:
            detail_key = {
                "credential_expired": "models.source.needs_action.oauth_expired",
                "credential_revoked": "models.source.needs_action.credential_revoked",
            }[decision.reason]
            return detail_key, cast(EventReason, decision.reason)
        if decision.reason == "balance_exhausted":
            return "models.source.needs_action.balance_exhausted", "balance_exhausted"
        if decision.reason == "account_banned":
            return "models.source.needs_action.account_banned", "account_banned"
        if decision.reason == "plan_excludes_product":
            return "models.source.needs_action.plan_excludes_product", "plan_excludes_product"
        if decision.reason == "spend_limit_reached":
            return "models.source.needs_action.spend_limit_reached", "spend_limit_reached"
        if decision.reason == "unclassified_error":
            return "models.source.error.unclassified", "unclassified_error"
        if decision.action == "fallback" and decision.reason is not None:
            return f"models.source.cooldown.{decision.reason}", cast(
                EventReason,
                decision.reason,
            )
        return "models.source.error.unclassified", "unclassified_error"

    async def _write_source_blocker_locked(
        self,
        config: ModelHubConfig,
        source: ModelHubSourceConfig,
        *,
        backend: EventAgent,
        model_id: str | None,
        detail_key: str,
        reason: EventReason,
        emit_event: bool = True,
        target_model_id: str | None = None,
        renewal: SignInRequired | None = None,
    ) -> bool:
        status: Literal["error", "needs_action"] = (
            "error"
            if reason == "unclassified_error"
            else "needs_action"
        )
        saved = source.state_for(target_model_id) if target_model_id is not None else source.state
        unchanged = saved.status == status and saved.detail_key == detail_key
        if unchanged and (renewal is None or "blocked_at" in source.subscription_times):
            return False
        state = ModelHubSourceStateConfig(status=status, detail_key=detail_key)
        if renewal is not None:
            times = {"blocked_at": self.now().isoformat()}
            if renewal.access_token_expires_at is not None:
                times["expires_at"] = renewal.access_token_expires_at.isoformat()
            source = replace(source, subscription_times=times, manual_test_identity=None)
        updated = self._replace_source(
            config, source.with_model_state(target_model_id, state) if target_model_id is not None
            else replace(source, state=state),
        )
        persisted = await self._save_runtime_config(config, updated)
        if unchanged:
            return False  # Backfill an older mark without a second transition or event.
        if persisted and target_model_id is not None:
            self.recovery.succeeded(source, target_model_id)
        if persisted and (target_model_id is None or not any(
            not model.retired and model.id != target_model_id
            and source.state_for(model.id).status not in {"needs_action", "error"}
            for model in source.models
        )):
            # Don't discard a usable sibling's reading. If the grant or the last
            # listed model is blocked, refresh the reading on the next request.
            self.quota.forget(source.id)
            await self.quota.flush_persisted()
        if persisted and emit_event:
            await run_owned_in_thread(
                self._record_event, agent=backend,
                kind="needs_action",
                model_id=model_id,
                reason=reason,
                from_source=source.id,
                from_label=source.display_name,
                provider_code=renewal.provider_code if renewal else None,
                now=(renewal.occurred_at if renewal else None) or self.now(),
            )
        return persisted

    async def probe_agent(self, backend: str, model_id: object = None) -> dict:
        while True:
            try:
                return await self._probe_agent_once(backend, model_id)
            except _InvocationUnsupported as skipped:
                # Explicit probes select one hop, not a fallback turn. A
                # permanent local limitation cannot restart as route churn.
                raise ModelHubError(skipped.reason, status=422) from None
            except _InvocationPlanChanged:
                continue

    async def _probe_agent_once(self, backend: str, model_id: object) -> dict:
        if backend not in MODEL_HUB_BACKENDS:
            raise ModelHubError("mapping_target_unavailable", status=409)
        async with self._mutation_lock:
            config = self.store.load()
            agent = self._agent(config, backend)
            if agent.mode == "direct":
                raise self._direct_mode_error()
            requested_model = (
                str(model_id).strip()
                if isinstance(model_id, str) and model_id.strip()
                else self._requested_model(agent)
            )
            unavailable = await self._read_unavailable_native_sources(config, backend)
            chain_payload = self._agent_chain(config, backend, requested_model, unavailable_source_ids=unavailable)
        candidate_payload = next(
            (item for item in chain_payload["chain"] if item["runnable"]),
            None,
        )
        if candidate_payload is None:
            supply_state = chain_payload["supply_state"]
            retry_at = min(
                (
                    item["retry_at"]
                    for item in chain_payload["chain"]
                    if item["retry_at"]
                ),
                key=parse_model_hub_timestamp,
                default=None,
            )
            raise ModelHubError(
                "probe_no_candidate",
                status=409,
                detail=f"models.probe.no_candidate.{supply_state}",
                data={
                    "supply": {
                        "supply_state": supply_state,
                        "retry_at": retry_at,
                    }
                },
            )
        source = self._source(config, candidate_payload["source_id"])
        verification_pending = source.verification_pending
        resolved_model = candidate_payload["model_id"]
        # The editor exposes a selector, but probes must exercise the concrete default.
        family = relay_families(source, backend).get(resolved_model)
        if family is not None:
            resolved_model = family.target(None)
        if source.supply_channel == "native_cli":
            ready = await self._read_native_ready(
                cast(BackendName, backend),
                source_after_cooldown_recovery(source, self.now()),
            )
            return {
                "contract_version": _service().PROBE_RESULT_CONTRACT_VERSION,
                "backend": backend,
                "channel": "native_cli",
                "reachable": ready,
                "source_id": source.id,
                "model_id": resolved_model,
                "latency_ms": None,
                "error": (
                    None
                    if ready
                    else "models.probe.native_cli_unavailable"
                ),
            }

        if backend == "vibey":
            reason = _service()._google_admission_skip_reason(source.protocol, source.protocol, resolved_model, False)
            if reason is not None:
                raise _InvocationUnsupported(reason)
        await self._prepare_engine_for_demand()
        started_at = _service().time.monotonic()
        settlement_generation = None
        inventory_member = True

        def admitted(generation: int, listed: bool) -> None:
            nonlocal settlement_generation, inventory_member
            settlement_generation = generation
            inventory_member = listed

        handle: InvokeHandle | None = None
        try:
            handle = await self._invoke_admitted(
                source=source,
                model_id=resolved_model,
                requested_model_id=chain_payload["model_id"],
                request=self._probe_request(source, resolved_model, backend),
                stream=False,
                backend=cast(BackendName, backend),
                excluded_source_ids=set(),
                on_admitted=admitted,
            )
            if handle.stream is not None:
                async for _chunk in handle.stream:
                    pass
            outcome = await self._engine_call(handle.outcome())
            decision = await self._classify_source_outcome(source, outcome, inventory_member=inventory_member)
            if decision.action == "refresh":
                await handle.close_stream()
                self.recovery.release(source.id, resolved_model, settlement_generation)
                handle = await self._invoke_admitted(
                    source=source,
                    model_id=resolved_model,
                    requested_model_id=chain_payload["model_id"],
                    request=self._probe_request(source, resolved_model, backend),
                    stream=False,
                    backend=cast(BackendName, backend),
                    excluded_source_ids=set(),
                    exact_retry=True,
                    on_admitted=admitted,
                )
                if handle.stream is not None:
                    async for _chunk in handle.stream:
                        pass
                outcome = await self._engine_call(handle.outcome())
                decision = _service().classify_outcome(outcome, refresh_attempted=True, inventory_member=inventory_member)
            elapsed_ms = max(0, round((_service().time.monotonic() - started_at) * 1000))
            reachable = decision.action == "return"
            if reachable:
                if self._verified_recovery_outcome(outcome):
                    await self._record_recovery_success(
                        source.id, settlement_generation,
                        backend=cast(BackendName, backend), model_id=chain_payload["model_id"], target_model_id=resolved_model,
                    )
                await self._verify_successful_source(
                    source.id, source.credential_ref, verification_pending, outcome,
                )
            error_key: Optional[str] = None
            latency_ms: Optional[int] = elapsed_ms
            if not reachable:
                error_key, event_reason = self._probe_failure(outcome, decision, recovery_managed=True)
                if error_key == "models.source.backoff.connection_failed":
                    latency_ms = None
                if event_reason is not None:
                    await self._settle_fallback_source(
                        source,
                        decision,
                        backend=cast(BackendName, backend),
                        model_id=chain_payload["model_id"], target_model_id=resolved_model,
                        detail_key=error_key,
                        settlement_generation=settlement_generation,
                        outcome=outcome,
                    )
            return {
                "contract_version": _service().PROBE_RESULT_CONTRACT_VERSION,
                "backend": backend,
                "channel": "hub",
                "reachable": reachable,
                "source_id": source.id,
                "model_id": resolved_model,
                "latency_ms": latency_ms,
                "error": error_key,
            }
        finally:
            try:
                if handle is not None:
                    await await_owned_task(asyncio.create_task(handle.close_stream()))
            finally:
                self.recovery.release(source.id, resolved_model, settlement_generation)

    @staticmethod
    def note_turn_mode(
        turn_id: str,
        mode: Literal["direct", "hub"],
    ) -> None:
        """Store the mode on the message row whose lifetime defines the turn."""

        normalized = str(turn_id or "").strip()
        if not normalized:
            return
        with _service().get_cached_sqlite_engine().begin() as conn:
            conn.execute(
                messages.update()
                # The indexed expression, verbatim: a seek on this turn's rows
                # instead of a scan of every Message under the write lock.
                .where(literal_column(MESSAGE_TURN_ID_SQL) == normalized)
                .values(
                    metadata_json=func.json_set(
                        messages.c.metadata_json,
                        "$.model_hub_mode",
                        mode,
                    )
                )
            )

    @staticmethod
    def _known_turn(
        turn_id: str,
    ) -> tuple[Optional[str], Optional[Literal["direct", "hub"]]]:
        # The turn's row is found alone, by the indexed expression: joined to
        # ``agent_sessions``, whose ``metadata_json`` shares the column name, the
        # expression's unqualified column would be ambiguous.
        turn_row = (
            select(
                messages.c.session_id,
                func.json_extract(
                    messages.c.metadata_json,
                    "$.model_hub_mode",
                ).label("mode"),
            )
            .where(literal_column(MESSAGE_TURN_ID_SQL) == turn_id)
            .limit(1)
            .subquery()
        )
        try:
            with _service().get_cached_sqlite_engine().connect() as conn:
                row = conn.execute(
                    select(
                        agent_sessions.c.agent_backend.label("backend"),
                        turn_row.c.mode,
                    ).select_from(
                        turn_row.join(
                            agent_sessions,
                            turn_row.c.session_id == agent_sessions.c.id,
                        )
                    )
                ).mappings().first()
        except Exception:
            return None, None
        if row is None:
            return None, None
        mode = row["mode"]
        return (
            str(row["backend"]),
            mode if mode in {"direct", "hub"} else None,
        )

    def _turn_correlation(self) -> Any:
        correlation = getattr(self, "correlation", None)
        if correlation is not None:
            return correlation
        gateway = getattr(self, "turn_gateway", None) or getattr(self, "gateway", None)
        return getattr(gateway, "correlation", None)

    def get_turn_provenance(self, turn_id: object) -> dict:
        normalized = str(turn_id or "").strip()
        if not normalized:
            raise ModelHubError("turn_not_found", status=404)
        record = self.provenance.get(normalized)
        if record is not None:
            return record
        backend, mode = self._known_turn(normalized)
        if backend is None:
            raise ModelHubError("turn_not_found", status=404)
        detail = (
            "models.provenance.direct_mode"
            if mode == "direct"
            else "models.provenance.attribution_ambiguous"
        )
        raise ModelHubError(
            "provenance_unavailable",
            status=409,
            detail=detail,
        )

    async def get_turn_provenance_async(
        self,
        turn_id: object,
        *,
        settlement_wait_seconds: float | None = None,
    ) -> dict:
        normalized = str(turn_id or "").strip()
        if not normalized:
            raise ModelHubError("turn_not_found", status=404)
        correlation = self._turn_correlation()
        waiter = getattr(correlation, "wait_for_finishing_settlement", None)
        if callable(waiter):
            timeout = (
                PROVENANCE_SETTLEMENT_WAIT_SECONDS
                if settlement_wait_seconds is None
                else settlement_wait_seconds
            )
            await waiter(normalized, timeout=timeout)
        return await asyncio.to_thread(self.get_turn_provenance, normalized)

    def get_model_provenance(self, backend: str, model_id: object) -> dict | None:
        if backend not in MODEL_HUB_BACKENDS or not isinstance(model_id, str) or normalized_model_id(model_id) != model_id:
            raise ModelHubError("mapping_target_unavailable", status=409)
        agent = self.store.load().agents[backend]
        if model_id not in self._agent_menu_model_ids(agent):
            raise ModelHubError("mapping_target_unavailable", status=409)
        return self.provenance.latest_for_model(backend, model_id)

    async def runtime_status(self) -> dict:
        self._somebody_looks_at_the_download()
        status = await self.reconcile_runtime_installation()
        if status is None:
            status = await self._engine_call(self.adapter.status())
        return _service()._runtime_payload(
            self._runtime_status_after_demand(status),
            enabled=self.store.load().enabled,
        )

    async def runtime_install(self) -> dict:
        async with self._runtime_lifecycle_lock:
            status = await self.reconcile_runtime_installation()
            if status is None:
                status = await self._engine_call(self.adapter.status())
            status = self._runtime_status_after_demand(status)
            enabled = self.store.load().enabled
            if status.health is not EngineHealth.NOT_INSTALLED:
                return _service()._runtime_payload(status, enabled=enabled)
            install = getattr(self.adapter, "install", None)
            if not callable(install):
                raise ModelHubError("engine_down", status=503)
            return _service()._runtime_payload(
                await self._engine_call(install()),
                enabled=enabled,
            )

    async def engine_status(self) -> dict:
        return await self.adapter.engine_status()

    async def engine_operation(self, *, update: bool = False) -> dict:
        return await self.adapter.request_engine_operation(update=update)

    async def runtime_ensure_dependency(
        self,
        *,
        force: bool = False,
        offline: bool = False,
    ) -> dict:
        """Repair the lifecycle-required engine without changing run intent or adopting a candidate."""

        async with self._runtime_lifecycle_lock:
            if not offline:
                from core.avault_verification import clear_avault_verification_cache

                clear_avault_verification_cache()
            await self.reconcile_runtime_installation()
            result = await self._ensure_runtime_dependency(
                force=force,
                offline=offline,
            )
            enabled = self.store.load().enabled
            result_health = getattr(getattr(result, "status", None), "health", None)
            if self._runtime_resume_deferred and result_health is EngineHealth.OK:
                self._runtime_resume_deferred = False
            # Only retry a startup resume already authorized by custody recovery
            # (never bypass failed native migration recovery or start an idle
            # disabled runtime). Covers both UI startup reconcile and earlier
            # controller-side avault repairs, as well as a deferred INSTALLING
            # start whose post-install launch did not reach OK.
            if (
                not offline
                and self._runtime_resume_authorized
                and enabled
                and not self._runtime_resume_stopped
            ):
                task = self._runtime_resume_task
                if task is not None and not task.done():
                    self._runtime_resume_retry_requested = True
                elif self._runtime_resume_failed or (
                    self._runtime_resume_deferred
                    and result_health not in {EngineHealth.OK, EngineHealth.INSTALLING}
                ):
                    self._runtime_resume_task = asyncio.create_task(
                        self._resume_runtime_intent(),
                        name="model-hub-runtime-resume",
                    )
            return _service().runtime_dependency_payload(
                result,
                enabled=enabled,
            )

    async def engine_locked(self) -> bool:
        """Whether the engine was given up, so that no request is answered before a person presses Retry."""
        locked = getattr(self.adapter, "engine_locked", None)
        return callable(locked) and await locked()

    async def retry_locked_engine(self) -> None:
        """Only for a person's press, in Models or under a failed message."""
        retry = getattr(self.adapter, "retry_locked_engine", None)
        if callable(retry):
            await self._engine_call(retry())

    async def runtime_start(self, *, automatic: bool = False) -> dict:
        """``automatic``: a page asks for it by itself. It brings a try of a given-up engine forward as a message does, and
        never one that could take Avibe down: the page would come back with Avibe and do it again."""
        async with self._runtime_lifecycle_lock:
            await self.reconcile_runtime_installation()
            async with self._mutation_lock:
                previous = self.store.load()
                updated = self._clone_config(previous)
                updated.enabled = True
                updated.runtime_default_applied = True
                await self._save_projection_neutral(previous, updated)
                # A start renders the persisted projection, whose text-only
                # marks come from the catalog copy of its last sync. Syncing
                # here gives an explicit start the current copy's marks.
                self._engine_synced = False
            try:
                due, clock = await self._next_engine_try(), self.recovery.monotonic
                if not automatic or due is None or (
                    (not due.cut_off or due.at <= self.now().timestamp() and not due.when_quiet)
                    and (self._engine_tried is None or clock() - self._engine_tried >= ENGINE_TRIES_APART_SECONDS)
                ):
                    if due is not None:
                        self._engine_tried = clock()
                    await self.retry_locked_engine()
                await self._prepare_engine_for_demand(wait_for_resume=False)
                status = await self._engine_call(self.adapter.start())
            finally:
                self.recovery.notify()  # Who waits for the engine goes on, or says when it is tried next.
            self._runtime_resume_failed = False
            self._runtime_resume_deferred = (
                getattr(status, "health", None) is EngineHealth.INSTALLING
            )
            return _service()._runtime_payload(status, enabled=True)

    async def runtime_stop(self) -> dict:
        async with self._runtime_lifecycle_lock:
            await self.reconcile_runtime_installation()
            async with self._mutation_lock:
                previous = self.store.load()
                hub_backends = sorted(
                    backend
                    for backend, agent in previous.agents.items()
                    if agent.mode == "hub"
                    and (backend != "vibey" or agent.models)
                )
                if hub_backends:
                    raise ModelHubError(
                        "runtime_in_use",
                        status=409,
                        data={"backends": hub_backends},
                    )
                stop_runtime = getattr(self.adapter, "stop_runtime", None)
                if not callable(stop_runtime):
                    raise ModelHubError("engine_down", status=503)
                status = await self._engine_call(stop_runtime())
                if status.health is EngineHealth.INSTALLING:
                    raise ModelHubError("runtime_busy", status=409)
                updated = self._clone_config(previous)
                updated.enabled = False
                updated.runtime_default_applied = True
                await self._save_projection_neutral(previous, updated)
                self._startup_wait_stopped.set()
                self.recovery.notify()  # A message that waits for the first engine is told now.
                self._runtime_resume_failed = False
                self._runtime_resume_deferred = False
                self._runtime_resume_retry_requested = False
                return _service()._runtime_payload(status, enabled=False)

    def migration_scan(self) -> dict:
        try:
            pending = self.migration_journal.load()
        except (TakeoverStateError, OSError):
            raise ModelHubError("migration_item_conflict", status=409) from None
        if pending is not None:
            # Resume the selected operation even though native credentials
            # have already been withdrawn. Never expose the private journal.
            # Older journals include per-row review fields. Keep the saved
            # operation intact and project only the grouped scan contract.
            legacy = {"requires_confirmation", "base_url", "config_sections"}
            return {"items": [
                {key: value for key, value in row.items() if key not in legacy}
                for row in pending["items"]
            ]}
        config = self.store.load()
        roots = self.migration_project_roots()
        items = _service().scan_native_configs(
            config,
            mask_credential=_service()._mask_credential,
            home=self.migration_home,
            validate_base_url=_service()._validated_base_url,
            project_roots=roots,
            clean_native_stores=(self.migration_journal.completed() or {}).get("clean_native_stores"),
            retained_native_ids=(self.migration_journal.completed() or {}).get("retained_native_ids"),
            legacy_auth=(
                self.store.native_auth_snapshot(tuple(sorted(MODEL_HUB_NATIVE_BACKENDS)))
                if isinstance(self.store, V2ModelHubConfigStore) else None
            ),
        )
        return {
            "items": [item.to_payload() for item in items],
            "silent_projects": self._project_names(silent_projects(items, roots)),
        }

    async def migration_apply(self, item_ids: object, clean_api_keys: object = False) -> dict:
        from core.backend_restart import NativeMigrationBlockedError
        from vibe.native_oauth_store import NativeOAuthError, NativeOAuthPermissionError

        try:
            if not isinstance(clean_api_keys, bool):
                raise MigrationConflictError
            selection = (
                (tuple(sorted(item_ids)), clean_api_keys)
                if isinstance(item_ids, list) and all(isinstance(value, str) for value in item_ids)
                else None
            )
            task = self._migration_task
            if task is not None and not task.done():
                if selection != self._migration_item_ids:
                    raise ModelHubError("migration_native_busy", status=409)
            else:
                task = asyncio.create_task(_service().apply_native_migration(
                    self, item_ids, mask_credential=_service()._mask_credential,
                    validate_base_url=_service()._validated_base_url,
                    clean_api_keys=clean_api_keys,
                ), name="model-hub-native-takeover")
                self._migration_task = task
                self._migration_item_ids = selection
            applied, added_to, left_out = await await_owned_task(task)
            self._settle_absent_later()
        except MigrationCredentialsInvalidError:
            raise ModelHubError("migration_credentials_invalid", status=409) from None
        except MigrationReauthorizationRequiredError:
            raise ModelHubError("migration_reauthorization_required", status=409) from None
        except NativeMigrationBlockedError as error:
            _service()._log_native_refusal("Model Hub migration", error)
            code = (
                "migration_runtime_stopping"
                if error.reason in _service()._RUNTIME_STOPPING_REASONS
                else "migration_native_busy"
            )
            raise ModelHubError(code, status=409) from None
        except (NativeOAuthPermissionError, PermissionError):
            raise ModelHubError("migration_permission_needed", status=409) from None
        except (TakeoverStateError, NativeOAuthError):
            raise ModelHubError("migration_configuration_blocked", status=409) from None
        except MigrationPausedError:
            self._finish_takeover_later()
            raise ModelHubError("migration_recovery_pending", status=409) from None
        except (MigrationConflictError, OSError):
            raise ModelHubError("migration_item_conflict", status=409)
        except ModelHubError as exc:
            try:
                pending = self.migration_journal.load()
            except (TakeoverStateError, OSError):
                self.migration_blocked_backends.update(MODEL_HUB_NATIVE_BACKENDS)
                raise ModelHubError("migration_configuration_blocked", status=409) from None
            if pending is not None and pending["phase"] == "exposed":
                raise ModelHubError("migration_recovery_pending", status=409) from None
            if exc.code != "discovery_failed":
                raise
            raise ModelHubError("migration_item_conflict", status=409) from None
        return {
            "applied": applied,
            "sources": self.list_sources(),
            "added_to": added_to,
            "silent_projects": await asyncio.to_thread(self._project_names, left_out.projects),
            "shell_kept": left_out.shell_kept,
        }

    def _project_names(self, roots: Collection[Path]) -> list[str]:
        """An import that is done is not reported as failed because a name cannot be looked up."""
        try:
            return self.migration_project_names(roots)
        except Exception:
            logger.warning("Model Hub could not look up the names of projects", exc_info=True)
            return [root.name or str(root) for root in roots]


__all__ = [
    "UserTestCall",
    "_ACCOUNT_QUOTA_WINDOWS",
    "_ModelHubUsageAndProbeMixin",
    "_QUOTA_PAUSE_REASONS",
    "_background_discovery_period",
    "_call_usage",
    "_paused_for_quota",
    "_project_opencode_public_models",
    "_quota_used_up",
    "_runtime_payload",
    "ensure_runtime_dependency",
    "load_opencode_public_models",
    "project_opencode_public_model",
    "runtime_dependency_payload",
]
