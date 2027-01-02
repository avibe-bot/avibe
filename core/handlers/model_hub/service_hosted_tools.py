"""Hosted tools, source filter, and image tool methods for ModelHubService."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional

from config.v2_config import (
    ModelHubConfig,
    ModelHubSourceConfig,
    hosted_tool_setting,
    is_model_hub_model_id,
    model_hub_builtin_source,
    model_hub_search_service,
)
from core.agent_core.messages import HostedCost
from core.agent_core.tools.hosted import image_model_names
from vibe.backend_model_catalog import ImageModelSpec, native_google_image
from vibe.i18n import t as i18n_t
from vibe.model_hub_runtime.api_key_vendors import catalog_api_key_vendor_label

from .adapter import InvokeCancelledError, RawCallOutcome, RawOutcomeKind
from .async_owner import await_owned_task
from .capability_evidence import EvidenceFeature, EvidenceRecord, EvidenceStatus, identity_digest, utc_text
from .classification import machine_codes_name_model, names_model_refusal
from .config_store import ModelHubError
from .evidence_rules import LearnedEvidence
from .hosted_admission import HostedContent
from .provenance import has_readable_provider_detail
from .hosted_executor import (
    ExecutorCall,
    ExecutorCallRefused,
    ExecutorResponseRefused,
    Failure,
    ResponsesStreamReader,
    anthropic_result,
    call_timeout,
    executor_request,
    executor_streams,
    failed_record,
    failure,
    google_result,
    parse_call,
    provider_charges,
    responses_result,
    without_page_text,
)
from .hosted_images import (
    google_image_request,
    image_request,
    image_result,
    parse_image_call,
    unsupported_argument,
)
from .hosted_tools import (
    IMAGE_CALL,
    IMAGE_TOOL,
    ImageInventory,
    ExecutorCandidate,
    HostedEvidence,
    HostedToolSettingRefused,
    admitted_image,
    executor_vendors,
    freeze_turn_tools,
    image_for_call,
    image_models_of,
    live_image_inventory,
    retained_image_model_ids,
)
from .hosted_turn import ExecutorSlot, TurnHostedTools
from .request import ModelHubRequest
from .source_filter import SOURCE_FILTER_TOOLS, SourceFilterHooks, record_for
from .source_filter_rewrite import RewriteRunner
from .stream_wire import ProtocolSSEState, ProtocolUsageReport

# Keep the service logger name so log-level filters and caplog assertions stay identical.
logger = logging.getLogger("core.handlers.model_hub.service")


def _service():
    from . import service

    return service


def _executor_failure(outcome: RawCallOutcome | None, say: Callable[..., str], *, refused: str | None) -> Failure | None:
    """How a proxied hosted call failed, in the user's language and by its code; None when it succeeded.

    ``refused`` names a bound the response itself broke (size, nesting).
    """

    if refused is not None:
        return failure(say, refused)
    if outcome is None or outcome.kind is RawOutcomeKind.SUCCESS:
        return None
    svc = _service()
    if outcome.error_code == svc.RESPONSE_TOO_LARGE:
        # The engine client cut an answer past its bound while it downloaded.
        return failure(say, "modelHub.hostedTools.tooLarge")
    if outcome.kind is RawOutcomeKind.TIMEOUT:
        return failure(say, "modelHub.hostedTools.timedOut")
    if outcome.kind is RawOutcomeKind.NETWORK_ERROR:
        return failure(say, "modelHub.hostedTools.unreachable")
    if outcome.kind is RawOutcomeKind.PROTOCOL_ERROR:
        return failure(say, "modelHub.hostedTools.unreadable")
    # The provider's own machine code and its redacted, bounded detail stay verbatim.
    detail = " ".join(
        part for part in (
            f"HTTP {outcome.http_status}" if outcome.http_status is not None else None,
            outcome.error_code,
        ) if part
    )
    if has_readable_provider_detail(outcome.upstream_detail):
        detail = f"{detail}: {outcome.upstream_detail}" if detail else outcome.upstream_detail
    if svc.classify_outcome(replace(outcome, stream_started=False)).reason == "server_error":
        # An overload or server error is transient: the provider did not refuse the call.
        return failure(say, "modelHub.hostedTools.providerUnavailable", detail=detail or outcome.kind.value)
    return failure(say, "modelHub.hostedTools.providerRefused", detail=detail or outcome.kind.value)


def _cost_payload(cost: HostedCost) -> dict[str, Any]:
    payload = {"basis": cost.basis} if cost.usd is None else {"basis": cost.basis, "usd": cost.usd}
    if cost.estimate is not None:
        payload["estimate"] = cost.estimate
    return payload


@dataclass(frozen=True)
class _HostedUpstreamCall:
    """How one upstream call a hosted tool made ended (``ModelHubService._hosted_upstream_call``)."""

    # The Source as the call's final admission saw it: what the call reports (billing, cost, name) follows it.
    source: ModelHubSourceConfig
    outcome: RawCallOutcome | None
    # A bound the response broke, as a failure key to show.
    refused: str | None
    timed_out: bool
    usage: ProtocolUsageReport | None
    # Whether the provider could have charged for it: it reported tokens or produced a response.
    billable: bool


@dataclass(frozen=True)
class _ExecutorAttempt:
    """One executor candidate a search chain called, as it settled (``vibey-hosted-tools.md`` §6)."""

    source: ModelHubSourceConfig
    model_id: str
    record: dict[str, Any]
    cost: Optional[HostedCost]
    # Whether the provider could have charged for it: it reported tokens or produced a response.
    billable: bool
    # Whether its failure passes the search to the next candidate.
    moves_on: bool
    kind: str = "model"
    superseded: bool = False

    @property
    def billing(self) -> str:
        return "metered" if self.kind == "service" else self.source.billing

    def execution(self) -> dict[str, Any]:
        protocol = "search_api" if self.kind == "service" else self.source.protocol
        execution: dict[str, Any] = {
            "mode": "proxy",
            "executor_origin": {
                "provider": self.source.vendor,
                "api": protocol,
                "model": self.model_id,
            },
            "executor_source_id": self.source.id,
            "executor_billing": self.billing,
        }
        if self.cost is not None:
            execution["cost"] = _cost_payload(self.cost)
        return execution

    def failed_attempt(self) -> dict[str, Any]:
        attempt: dict[str, Any] = {"source_id": self.source.id, "billing": self.billing}
        if self.cost is not None:
            attempt["cost"] = _cost_payload(self.cost)
        return attempt


class _ModelHubHostedToolsMixin:
    """Hosted tools, source filter, and image execution methods mixed into ModelHubService."""

    def search_reenable_trial_armed(self, source_id: str) -> bool:
        """Return whether one process-local search trial is waiting for admission."""

        return source_id in self._search_reenable_trials

    def search_reenable_trial_pending(self, source_id: str) -> bool:
        """Return whether a one-shot search trial is armed or in flight."""

        return (
            source_id in self._search_reenable_trials
            or source_id in self._search_reenable_trials_inflight
        )

    def reserve_search_reenable_trial(self, source_id: str) -> bool:
        """Atomically consume the one-shot search trial for one candidate."""

        if source_id not in self._search_reenable_trials:
            return False
        self._search_reenable_trials.remove(source_id)
        self._search_reenable_trials_inflight.add(source_id)
        return True

    def settle_search_reenable_trial(self, source_id: str) -> None:
        """Forget a trial after its admitted search attempt settles."""

        self._search_reenable_trials_inflight.discard(source_id)

    def _drop_search_reenable_trial(self, source_id: str) -> None:
        self._search_trial_epochs[source_id] = self._search_trial_epochs.get(source_id, 0) + 1
        self._search_trial_identities.pop(source_id, None)
        self._search_reenable_trials.discard(source_id)
        self._search_reenable_trials_inflight.discard(source_id)

    def _reserve_jina_fetch_slot(self, now: datetime, limit: int = 20) -> datetime | None:
        """Reserve one runtime-wide keyless Reader call in its rolling minute."""
        cutoff = now - timedelta(minutes=1)
        while self._jina_fetch_sent_at and self._jina_fetch_sent_at[0] <= cutoff:
            self._jina_fetch_sent_at.popleft()
        if len(self._jina_fetch_sent_at) >= limit:
            return self._jina_fetch_sent_at[0] + timedelta(minutes=1)
        self._jina_fetch_sent_at.append(now)
        return None

    def hosted_evidence(self, *, engine_release: str | None = None) -> HostedEvidence:
        """Memory-only current reader, or the identity a producing admission carried."""
        if engine_release is None:
            reader = getattr(self.adapter, "engine_release", None)
            engine_release = reader() if callable(reader) else self.engine_stamp
        return HostedEvidence(
            self.capability_evidence, engine_release or _service().UNKNOWN_ENGINE_RELEASE, self.avibe_release,
            frozenset(self._searches_itself),
        )

    def hosted_tools_status(self) -> dict:
        """Models → Tools: each tool's settings, saved and effective, and what real use showed."""

        return {
            "hosted_tools": _service().hosted_tools_status(
                self.store.load(),
                evidence=self.hosted_evidence(),
                spec_for=_service().hosted_tool_spec,
                image_price=self._image_price,
                search_trial_pending=self.search_reenable_trial_pending,
                search_cooldown_until=self._search_visible_cooldown,
            )
        }

    def _image_price(self, source: ModelHubSourceConfig, spec: ImageModelSpec) -> Optional[dict]:
        """One image's price for the Tools card: the vendor's list price, else an estimate, else None (never zero).

        Only an unqualified list price is one: a price for one size or quality would read as every image's, and the
        card names neither. The estimate values the overlay's ``tokens_per_image`` at the model's output token rate,
        through the one pricing owner.
        """

        listed = next((entry.price for entry in spec.prices if entry.size is None and entry.quality is None), None)
        if listed is not None:
            return {"usd": round(listed.usd_per_1k / 1000, 6), "basis": "list"}
        if spec.tokens_per_image is None:
            return None
        cost = self.hosted_call_cost(
            replace(source, billing="metered"),
            spec.id,
            (),
            usage=ProtocolUsageReport.of(input_tokens=0, cached_input_tokens=0, output_tokens=spec.tokens_per_image),
            counts={},
        )
        if cost is None or not cost.usd:
            # An estimate of zero means the model's rate is unknown, never that an image is free.
            return None
        return {"usd": cost.usd, "basis": "estimated"}

    async def set_hosted_tool(self, tool: str, payload: object) -> dict:
        """Change one hosted tool's settings, field by field; it applies from the next turn."""

        async with self._mutation_lock:
            previous = self.store.load()
            try:
                setting = _service().apply_hosted_tool_put(previous, tool, payload)
            except HostedToolSettingRefused as refused:
                raise ModelHubError(refused.code, status=refused.status) from None
            if previous.hosted_tools.get(tool) != setting:
                config = self._clone_config(previous)
                config.hosted_tools[tool] = setting
                await self._commit_synced(previous, config)
        return await asyncio.to_thread(self.hosted_tools_status)

    async def clear_hosted_refusals(self, tool: str, payload: object) -> dict:
        """Clear a tool's refusals on one Source (and model), or on every Source; it applies from the next request.

        Persisted before it takes effect: a failed write changes nothing, so what the user is shown holds after a
        restart.
        """

        try:
            matches = _service().clear_request(tool, payload)
        except HostedToolSettingRefused as refused:
            raise ModelHubError(refused.code, status=refused.status) from None
        async with self._mutation_lock:
            await self._clear_evidence(self.store.load(), matches)
            if tool == IMAGE_TOOL:
                self._engine_synced = False
        return await asyncio.to_thread(self.hosted_tools_status)

    async def clear_source_evidence(self, source_id: str, payload: object) -> dict:
        """Clear one effort refusal of a Source's model (capability model §5); answers the Source."""

        async with self._mutation_lock:
            config = self.store.load()
            source = next((item for item in config.sources if item.id == source_id), None)
            if source is None:
                raise ModelHubError("source_not_found", status=404)
            if not isinstance(payload, dict) or set(payload) != {"model_id", "feature"}:
                raise ModelHubError("invalid_parameter", status=400)
            model_id = payload["model_id"]
            try:
                feature = EvidenceFeature.from_payload(payload["feature"])
            except (TypeError, ValueError):
                raise ModelHubError("invalid_parameter", status=400) from None
            if not is_model_hub_model_id(model_id) or feature.kind != "effort":
                raise ModelHubError("invalid_parameter", status=400)
            await self._clear_evidence(
                config,
                lambda record: (record.source_id, record.model_id, record.feature) == (source_id, model_id, feature),
            )
            return {"source": self._source_payload(source, config)}

    async def _clear_evidence(
        self, config: ModelHubConfig, matches: Callable[[EvidenceRecord], bool], *, status: EvidenceStatus = "unsupported",
    ) -> None:
        """Clear under the Source mutation lock, so the identities it keeps are the ones the config holds."""

        try:
            await asyncio.to_thread(
                self.capability_evidence.clear, matches, status=status, live=lambda: self._evidence_sources(config),
            )
        except OSError:
            logger.warning("Model Hub could not persist an evidence clear; nothing changed", exc_info=True)
            raise ModelHubError("state_write_failed", status=500) from None

    async def record_hosted_refusals(
        self, source: ModelHubSourceConfig, refusals: Iterable[tuple[str, EvidenceFeature, str]],
        *, engine_release: str | None = None,
    ) -> None:
        """Record refusals no upstream narrow rule writes (an executor model, an image endpoint); memory first.

        Each is ``(model_id, feature, detail)`` under the producing engine's wire stamp. One call writes the batch, so sibling
        image models of one endpoint land together. A failed file write is logged; memory keeps them.
        """

        evidence = self.hosted_evidence(engine_release=engine_release or _service().UNKNOWN_ENGINE_RELEASE)
        records = [
            EvidenceRecord(
                source_id=source.id,
                model_id=model_id,
                feature=feature,
                status="unsupported",
                observed_at=self.now(),
                wire=evidence.wire_for(source, model_id),
                source_identity=identity_digest(source),
                detail=detail[:64],
            )
            for model_id, feature, detail in refusals
        ]
        if records:
            await asyncio.to_thread(
                self.capability_evidence.write_refusals,
                records,
                live=lambda: self._evidence_sources(self.store.load()),
                wire_for=lambda source, model: self.hosted_evidence().wire_for(source, model),
            )

    async def record_hosted_success(
        self, source: ModelHubSourceConfig, model_id: str, tool: str, mode: str,
        *, engine_release: str | None = None,
    ) -> None:
        """Record a real success of a hosted tool: update memory now and persist at most hourly."""

        record = EvidenceRecord(
            source_id=source.id,
            model_id=model_id,
            feature=EvidenceFeature.hosted(tool, "call"),
            status="verified",
            observed_at=self.now(),
            wire=self.hosted_evidence(engine_release=engine_release or _service().UNKNOWN_ENGINE_RELEASE).wire_for(source, model_id),
            source_identity=identity_digest(source),
            mode=mode,  # type: ignore[arg-type]
        )
        await asyncio.to_thread(
            self.capability_evidence.note_success, record, live=lambda: self._evidence_sources(self.store.load()), now=record.observed_at,
        )

    async def _learn_capability_evidence(
        self, source: ModelHubSourceConfig, model_id: str, request: Any, outcome: RawCallOutcome
    ) -> LearnedEvidence | None:
        """Record the one feature a 400 before output names, through the narrow rules; return it."""

        if outcome.rejection is None:
            return None
        learned = _service().learn_from_rejection(
            request,
            outcome.rejection,
            request_protocol=getattr(request, "protocol", ""),
            source=source,
            model_id=model_id,
            spec_for=_service().hosted_tool_spec,
        )
        if learned is None:
            return None
        evidence = self.hosted_evidence(engine_release=outcome.engine_release or _service().UNKNOWN_ENGINE_RELEASE)
        # Routing state: memory takes it before the re-render that follows, even if the file write fails. The store
        # drops it if the Source or the model's rendering changed while the request ran.
        await asyncio.to_thread(
            self.capability_evidence.write_refusal,
            EvidenceRecord(
                source_id=source.id,
                model_id=model_id,
                feature=learned.feature,
                status="unsupported",
                observed_at=self.now(),
                wire=evidence.wire_for(source, model_id),
                source_identity=identity_digest(source),
                detail=learned.detail,
            ),
            live=lambda: self._evidence_sources(self.store.load()),
            wire_for=lambda source, model: self.hosted_evidence().wire_for(source, model),
        )
        return learned

    def _admits_hosted(self, content: HostedContent, source: ModelHubSourceConfig, model_id: str) -> bool:
        """Whether this hop runs a request's hosted content with current positive evidence; memory only."""

        return _service().admits(
            content,
            source=source,
            model_id=model_id,
            spec_for=_service().hosted_tool_spec,
            evidence=self.hosted_evidence(),
        )

    def hosted_call_cost(
        self,
        source: ModelHubSourceConfig,
        model_id: str,
        tools: Iterable[str],
        *,
        usage: Optional[ProtocolUsageReport],
        counts: Mapping[str, int],
        reported_usd: Optional[float] = None,
    ) -> Optional[HostedCost]:
        """The cost of one hosted response served by ``source``/``model_id``; None when unknown, never zero.

        Vibey's ``hosted_summary`` and the gateway's ``ProxyExecution`` both ask
        here, so only the pricing module turns usage into money. Memory-only:
        the token price comes from the table the usage writer already holds, so
        a response that ends before the first table is read is simply unpriced.
        """

        prices = self.usage_writer.held_prices
        protocol = source.protocol
        priced = _service().hosted_response_cost(
            billing=source.billing,
            reported_usd=reported_usd,
            model_price=prices.price(model_id) if prices is not None else None,
            usage=usage,
            tool_prices={
                tool: (spec.price if (spec := _service().hosted_tool_spec(source.vendor, protocol, model_id, tool)) else None)
                for tool in tools
            },
            counts=counts,
        )
        if priced is None:
            return None
        basis, usd = priced
        return HostedCost(basis=basis, usd=None if usd is None else round(usd, 6))

    def context_price_steps(self, model_id: str) -> tuple[int, ...]:
        """Where ``model_id``'s list price steps up with its context (``pricing.context_price_steps``), ascending.

        Memory-only, like ``hosted_call_cost``: read from the table the usage writer already holds, so a hop resolved
        before the first table is read, or for a model with no price, reports none.
        """

        prices = self.usage_writer.held_prices
        return _service().context_price_steps(prices.price(model_id)) if prices is not None else ()

    def _admitted_executor(self, slot: ExecutorSlot, tool: str) -> ExecutorCandidate | None:
        """The chain's candidate as the current snapshot admits it, else None (``vibey-hosted-tools.md`` §6).

        The turn froze the order, not the Sources' runtime: a Source that is
        removed, no longer runs the tool on its executor model, or has refused
        it since is passed over, and so is one whose identity (base URL,
        credential, ...) changed since the chain was built. It reads the config,
        which grows with use: call it off the controller loop.
        """

        config = self.store.load()
        source = next((item for item in config.sources if item.id == slot.source_id), None)
        if source is None or identity_digest(source) != slot.identity:
            return None
        # The frozen model while it stays listed and runnable, even if the Source now lists one its vendor prefers.
        return _service().executor_candidate(source, slot.model_id, tool, evidence=self.hosted_evidence(), spec_for=_service().hosted_tool_spec)

    def _search_visible_cooldown(self, source_id: str, service_id: str) -> str | None:
        source = (
            model_hub_builtin_source(source_id)
            or next((item for item in self.store.load().sources if item.id == source_id), None)
        )
        if source is None:
            return None
        until = self._service_cooldowns.until(source, service_id, self.now())
        if until is None:
            return None
        # Keyless Exa's UI must expose even a short active cooldown so Retry now
        # remains available for provider rate limits.
        return utc_text(until) if model_hub_builtin_source(source_id) is not None or (until - self.now()).total_seconds() > 60 else None

    async def clear_service_cooldown(
        self, source_id: str, service_id: str | None = None, payload: object = None, tool: str = "web_search",
    ) -> dict:
        if payload not in (None, {}) or tool not in ("web_search", "web_fetch"):
            raise ModelHubError("invalid_parameter", status=400)
        async with self._mutation_lock:
            config = await asyncio.to_thread(self.store.load)
            source = model_hub_builtin_source(source_id) or self._source(config, source_id)
            if tool == "web_fetch":
                from vibe.model_hub_runtime.fetch_catalog import fetch_service
                service = fetch_service(source)
                if service is not None and service["kind"] == "local":
                    service = None  # Local cooldown is target-host scoped, never a whole-executor outage.
            else:
                service = model_hub_search_service(source)
            if service is None or (service_id is not None and service["service_id"] != service_id):
                raise ModelHubError("source_not_found", status=404)
            self._service_cooldowns.advance(source, service["service_id"], clear=True)
        return {}

    async def _run_fetch_chain(self, call: ExecutorCall, turn: TurnHostedTools, *, say: Callable[..., str]) -> dict:
        """Run the web_fetch service/local chain behind the shared activation switch."""
        from .fetch_chain import FetchChain
        return await FetchChain(self, call, turn, say).run()

    async def _run_search_chain(self, call: ExecutorCall, turn: TurnHostedTools, *, say: Callable[..., str]) -> dict:
        """Run the service/model chain; all response decoding and mapping stay off the loop."""
        return await _service().SearchChain(self, call, turn, say).run()

    async def run_hosted_tool(
        self,
        tool: str,
        payload: object,
        *,
        turn: TurnHostedTools | None,
        language: str = "en",
    ) -> dict:
        """Run a proxy call under its Turn's exclusive policy; never run scripts in simple mode."""

        if turn is not None and turn.rewrite is not None:
            answer = await self._run_hosted_tool(tool, payload, turn=turn, language=language)
            if tool not in turn.rewrite.config.tools:
                return answer
            return await turn.rewrite.hosted(tool, answer, lambda key, **params: i18n_t(key, language, **params))
        if turn is None or not turn.source_filter or tool not in SOURCE_FILTER_TOOLS or tool not in turn.tools:
            return await self._run_hosted_tool(tool, payload, turn=turn, language=language)
        try:
            # The model's own call is validated as usual before any hook sees it.
            call = await asyncio.to_thread(parse_call, tool, payload)
        except ExecutorCallRefused as refused:
            raise ModelHubError(refused.code, status=refused.status) from None

        def say(key: str, **params: str) -> str:
            return i18n_t(key, language, **params)

        async def run(arguments: dict) -> dict:
            try:
                return await self._run_hosted_tool(tool, {"arguments": arguments}, turn=turn, language=language)
            except ModelHubError as refused:
                # Arguments a before hook wrote take the tool's usual checks when they are sent; a refusal is the
                # call's failed output, which the after hook sees like any other.
                output = {"ok": False, "error": {
                    "code": refused.code, "message": say("modelHub.sourceFilter.refused", code=refused.code),
                }}
                url = str(arguments.get("url") or "") if tool == "web_fetch" else ""
                return {"record": await asyncio.to_thread(record_for, tool, output, requested_url=url)}

        return await _service().filtered_call(self._source_filter_hooks, tool, dict(call.arguments), run, say)

    @property
    def source_filter_hooks(self) -> SourceFilterHooks:
        """One hook runner/status owner for hosted calls and Vibey's local tool results."""
        return self._source_filter_hooks

    @staticmethod
    def _source_filter_entries(session_ids: tuple[str, ...]) -> list[dict]:
        from core.services.sessions import source_filter_session_entries

        if not session_ids:
            return []
        with _service().get_cached_sqlite_engine().connect() as conn:
            return source_filter_session_entries(conn, session_ids)

    def source_filter_status(self) -> dict:
        """Owner settings, including retained selections and their current eligibility."""
        setting = hosted_tool_setting(self.store.load(), "web_search")
        policy = setting.effective_source_filter
        entries = self._source_filter_entries(policy.session_ids)
        return {
            **policy.to_payload(), "mode": policy.effective_mode, "simple": policy.simple.to_payload(),
            "simple_ready": policy.simple.ready, "x_search_supported": True,
            "selected_sessions": entries, "selected_count": len(entries),
            "eligible_count": sum(entry["selectable"] for entry in entries),
            **self._source_filter_hooks.status(),
        }

    def source_filter_sessions(self, payload: dict) -> dict:
        from core.services.sessions import list_source_filter_sessions

        if not isinstance(payload, dict) or set(payload) - {"q", "include_background", "page", "limit"}:
            raise ModelHubError("invalid_parameter", status=400)
        q = payload.get("q", "")
        background = payload.get("include_background", False)
        page, limit = payload.get("page", 1), payload.get("limit", 50)
        if (
            not isinstance(q, str) or len(q) > 200 or not isinstance(background, bool)
            or type(page) is not int or not 1 <= page <= 1_000_000
            or type(limit) is not int or not 1 <= limit <= 100
        ):
            raise ModelHubError("invalid_parameter", status=400)
        with _service().get_cached_sqlite_engine().connect() as conn:
            return list_source_filter_sessions(conn, q=q, include_background=background, page=page, limit=limit)

    async def set_source_filter(self, payload: object) -> dict:
        """Merge only supplied fields. Off retains scope/list; the next Turn freezes the result."""
        if not isinstance(payload, dict) or not payload or set(payload) - {"enabled", "scope", "session_ids", "mode", "simple"}:
            raise ModelHubError("invalid_parameter", status=400)
        async with self._mutation_lock:
            previous = await asyncio.to_thread(self.store.load)
            setting = hosted_tool_setting(previous, "web_search")
            current = setting.effective_source_filter
            try:
                policy = current.updated(payload)
            except ValueError as error:
                code = str(error) if str(error).startswith("invalid_source_filter_") else "invalid_parameter"
                raise ModelHubError(code, status=400, detail="modelHub.errors.invalid_parameter") from None
            added = tuple(session_id for session_id in policy.session_ids if session_id not in current.session_ids)
            entries = await asyncio.to_thread(self._source_filter_entries, added)
            if any(not entry["selectable"] for entry in entries):
                raise ModelHubError("invalid_parameter", status=400)
            if policy != current or setting.source_filter_policy is None:
                config = await asyncio.to_thread(self._clone_config, previous)
                config.hosted_tools["web_search"] = replace(
                    setting, source_filter=policy.legacy_enabled, source_filter_policy=policy,
                )
                await self._commit_synced(previous, config)
        return await asyncio.to_thread(self.source_filter_status)

    async def _run_hosted_tool(
        self,
        tool: str,
        payload: object,
        *,
        turn: TurnHostedTools | None,
        language: str = "en",
    ) -> dict:
        """Run one proxied search on its turn's executor chain (``vibey-hosted-tools.md`` §6).

        ``turn`` is what the caller's live turn froze; a tool outside it is
        refused, unrun. The chain tries the turn's executors in order, each
        admitted on the snapshot it is called on, within one deadline. It moves
        on after a failure normal routing fails over from, a narrow-rule
        refusal, a refusal of the executor model, or a failure mid-response;
        any other outcome ends it. Every candidate called is metered on its own
        Source. A proxy call may update service-local retry state; configured
        Source health changes only from an actual sent provider outcome and
        remains identity/generation fenced.
        """

        def say(key: str, **params: str) -> str:
            return i18n_t(key, language, **params)

        try:
            # Validation is proportional to the request: off the controller loop.
            call = await asyncio.to_thread(parse_call, tool, payload)
        except ExecutorCallRefused as refused:
            raise ModelHubError(refused.code, status=refused.status) from None
        if turn is None or tool not in turn.tools:
            raise ModelHubError("tool_not_enabled", status=409)
        if tool == "web_fetch" and not _service().hosted_tools_module.WEB_FETCH_ACTIVE:
            raise ModelHubError("tool_not_enabled", status=409)
        if tool == "web_fetch":
            return await self._run_fetch_chain(call, turn, say=say)
        if tool == "web_search" and turn.prefer_native is not None:
            return await self._run_search_chain(call, turn, say=say)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + call_timeout(tool)
        attempts: list[_ExecutorAttempt] = []
        for slot in turn.executors.get(tool, ()):
            if loop.time() >= deadline:
                break
            attempt = await self._executor_attempt(call, slot, deadline=deadline, say=say)
            if attempt is None:
                continue
            attempts.append(attempt)
            if not attempt.moves_on:
                break
        if not attempts:
            evidence = self.hosted_evidence()
            # The config grows with use: read it off the controller loop.
            refused = await asyncio.to_thread(
                lambda: _service().refused_executors(
                    self.store.load(), tool, evidence=evidence, spec_for=_service().hosted_tool_spec,
                    frozen=turn.executors.get(tool, ()),
                )
            )
            if refused:
                # Sources that run the tool exist and refused it: clearing that refusal is the fix, not another key.
                names = say("modelHub.hostedTools.listSeparator").join(source.display_name for source in refused)
                text = say(f"modelHub.hostedTools.noExecutor.{tool}.refused", sources=names)
                return {"record": failed_record(Failure(text, None))}
            vendors = [catalog_api_key_vendor_label(vendor) or vendor for vendor in executor_vendors(tool)]
            form = "one" if len(vendors) == 1 else "several"
            listed = say("modelHub.hostedTools.listSeparator").join(vendors)
            # Which providers to add is this call's own fact: worded in the user's language and shown as written.
            no_source = Failure(say(f"modelHub.hostedTools.noExecutor.{tool}.{form}", vendors=listed), None)
            return {"record": failed_record(no_source)}
        # The record is the last attempt's; earlier billable ones are listed, each with its own billing.
        last = attempts[-1]
        record = last.record
        if last.moves_on:
            # Every candidate was tried and failed: say which, so the user sees whether retrying or those Sources is the issue.
            tried = ", ".join(dict.fromkeys(attempt.source.display_name for attempt in attempts))
            # Its reason keeps its code; the Sources tried follow in its text.
            last_failure = Failure(record["error"], record["error_code"])
            record = failed_record(
                last_failure.also(say("modelHub.hostedTools.triedSources", sources=tried)), record.get("sources"),
            )
        execution = last.execution()
        failed_attempts = [attempt.failed_attempt() for attempt in attempts[:-1] if attempt.billable]
        if failed_attempts:
            execution["failed_attempts"] = failed_attempts
        return {"record": record, "execution": execution}

    async def generate_image(self, payload: object) -> dict:
        """One standalone, metered call. No turn, gateway token, or chat route is needed."""

        def inventory() -> ImageInventory | None:
            return live_image_inventory(self.store.load(), evidence=self.hosted_evidence())

        def say(key: str, **params: str) -> str:
            return i18n_t(key, "en", **params)

        snapshot = await asyncio.to_thread(inventory)
        try:
            # Reference images are megabytes of base64: validated off the controller loop.
            call = await asyncio.to_thread(parse_image_call, payload)
        except ExecutorCallRefused as refused:
            raise ModelHubError(refused.code, status=refused.status) from None
        if snapshot is None:
            raise ModelHubError("tool_not_enabled", status=409)
        choice = image_for_call(snapshot, call.model)
        if choice is None:
            raise ModelHubError("image_model_unavailable", status=409)
        call = replace(call, model=choice.model_id)
        others = any(item.model_id != call.model for item in snapshot.models)

        def failed(reason: Failure) -> dict:
            # The pointer to the model list follows the reason in its text; its code stays its own.
            if others:
                reason = reason.also(say("modelHub.hostedTools.imageAlternatives"))
            return {"record": failed_record(reason)}

        unsupported = unsupported_argument(call, choice.spec)
        if unsupported is not None:
            takers = image_model_names(item.model_id for item in snapshot.models if unsupported_argument(call, item.spec) is None)
            text = say("modelHub.hostedTools.imageParamUnsupported", model=call.model, param=unsupported)
            if takers:
                text = f"{text} {say('modelHub.hostedTools.imageParamTakers', models=takers)}"
            return {"record": failed_record(Failure(text, "image_param_unsupported"))}

        async def admitted() -> ModelHubSourceConfig | None:
            # The config grows with use: read it off the controller loop.
            config = await asyncio.to_thread(self.store.load)
            if not hosted_tool_setting(config, IMAGE_TOOL).enabled:
                return None
            return admitted_image(config, choice, evidence=self.hosted_evidence())

        unavailable = Failure(say("modelHub.hostedTools.imageModelUnavailable", model=call.model), "image_model_unavailable")
        source = await admitted()
        if source is None:
            return failed(unavailable)
        google = native_google_image(source.protocol, call.model)
        if google:
            request = ModelHubRequest(google_image_request(call), protocol="google_images")
        else:
            # Data URLs can be megabytes; build them off the controller loop.
            request = ModelHubRequest(await asyncio.to_thread(
                image_request, call, choice.spec, api_key=source.kind == "api_key",
            ), protocol="openai_images")
        body = bytearray()

        async def feed(chunk: bytes) -> None:
            if len(body) + len(chunk) > _service().IMAGE_RESPONSE_MAX_BYTES:
                raise ExecutorResponseRefused("modelHub.hostedTools.tooLarge")
            body.extend(chunk)

        called = await self._hosted_upstream_call(
            source, call.model, request, stream=False,
            deadline=asyncio.get_running_loop().time() + _service().IMAGE_TIMEOUT_SECONDS, feed=feed,
            admitted_now=admitted,
        )
        if called is None:
            return failed(unavailable)
        source = called.source
        outcome = called.outcome
        failed_reason = _executor_failure(outcome, say, refused=called.refused)
        # The bytearray itself goes to the worker: no copy of the answer on the loop.
        # Every images endpoint offered makes one image when the call names no n.
        result = await asyncio.to_thread(
            image_result, body, say, asked=call.n or 1, google=google,
        ) if failed_reason is None else None
        execution: dict[str, Any] = {
            "mode": "direct",
            "executor_origin": {"provider": source.vendor, "api": source.protocol, "model": call.model},
            "executor_source_id": source.id,
            "executor_billing": source.billing,
        }
        cost = self._image_call_cost(
            source, choice.spec, usage=called.usage, images=len(result.images) if result is not None else 0,
            generation=result.generation if result is not None else None,
        )
        if cost is not None:
            execution["cost"] = _cost_payload(cost)
        if result is None or result.record["status"] != "completed":
            # A rejection may be about a provider-specific option, not the model or endpoint.
            if not call.options and outcome is not None and outcome.kind is not RawOutcomeKind.SUCCESS:
                await self._learn_image_refusal(source, call.model, outcome, advertised=choice in snapshot.models)
            if failed_reason is None and result is not None:
                failed_reason = Failure(result.record["error"], result.record.get("error_code"))
            answer = failed(failed_reason or failure(say, "modelHub.hostedTools.unreadable"))
            return {**answer, "execution": execution}
        async with self._mutation_lock:
            # A response can finish after the model was removed. It still delivers and meters, but it
            # must not create the evidence that would reintroduce a model the latest inventory withdrew.
            if await admitted() is not None:
                await self.record_hosted_success(
                    source, call.model, IMAGE_TOOL, "direct", engine_release=outcome.engine_release if outcome else None,
                )
        execution["executor_source_name"] = source.display_name
        answer: dict[str, Any] = {"record": result.record, "execution": execution, "images": [
            {"data": data} for data in result.images
        ]}
        if result.generation is not None:
            answer["generation"] = dict(result.generation)
        return answer

    async def _learn_image_refusal(
        self, source: ModelHubSourceConfig, model_id: str, outcome: RawCallOutcome, *, advertised: bool,
    ) -> None:
        """The image narrow rule (§3.2): an upstream refusal of the model or of the endpoint, before any output.

        The engine's own refusals reach here as local failures, never as an
        upstream status, so they never teach. A refusal of the endpoint itself
        (a 404: the path is not served) holds for every image model the Source
        registers there, so sibling models do not each fail once.
        """

        if (
            outcome.kind is not RawOutcomeKind.HTTP_ERROR
            or outcome.stream_started
            or outcome.http_status not in {400, 404}
        ):
            return
        names_model = machine_codes_name_model(outcome)
        if not names_model and outcome.http_status != 404:
            return
        detail = f"{outcome.http_status} {outcome.error_code or outcome.error_type or 'error'}"[:64]

        def current_source() -> ModelHubSourceConfig | None:
            identity = identity_digest(source)
            return next((item for item in self.store.load().sources
                         if item.id == source.id and identity_digest(item) == identity), None)

        async with self._mutation_lock:
            live = await asyncio.to_thread(current_source)
            if live is None:
                return
            retained_ids = await asyncio.to_thread(retained_image_model_ids, live, self.capability_evidence)
            refused = [model_id]
            # Explicit aliases and model-specific generateContent URLs say nothing about other IDs.
            if not names_model and advertised and not native_google_image(source.protocol, model_id):
                specs = await asyncio.to_thread(image_models_of, live, retained_ids=retained_ids)
                siblings = (spec.id for spec in specs if not native_google_image(live.protocol, spec.id))
                refused = list(dict.fromkeys([model_id, *siblings]))
            await self.record_hosted_refusals(
                source, [(refused_id, IMAGE_CALL, detail) for refused_id in refused], engine_release=outcome.engine_release,
            )
            if any(refused_id in retained_ids for refused_id in refused):
                self._engine_synced = False

    def _image_call_cost(
        self,
        source: ModelHubSourceConfig,
        spec: ImageModelSpec,
        *,
        usage: Optional[ProtocolUsageReport],
        images: int,
        generation: Mapping[str, str] | None,
    ) -> Optional[HostedCost]:
        """One image call's cost: included, the list price per delivered image, else its tokens; None when unknown."""

        if source.billing == "monthly":
            return HostedCost(basis="included", usd=None)
        size = (generation or {}).get("size")
        quality = (generation or {}).get("quality")
        matching = [
            entry for entry in spec.prices
            if entry.size in {None, size} and entry.quality in {None, quality}
        ]
        if matching and images:
            # The most specific price that applies to what was delivered.
            price = max(matching, key=lambda entry: (entry.size is not None) + (entry.quality is not None)).price
            return HostedCost(basis="list", usd=round(price.usd_per_1k / 1000 * images, 6))
        return self.hosted_call_cost(source, spec.id, (), usage=usage, counts={})

    async def _executor_attempt(
        self,
        call: ExecutorCall,
        slot: ExecutorSlot,
        *,
        deadline: float,
        say: Callable[..., str],
        admission: Callable[[], Awaitable[ModelHubSourceConfig | None]] | None = None,
    ) -> _ExecutorAttempt | None:
        """Call one executor candidate; None when this snapshot does not admit it, so nothing ran."""

        tool, model_id = call.tool, slot.model_id
        candidate = await asyncio.to_thread(self._admitted_executor, slot, tool)
        if candidate is None:
            return None
        source = candidate.source
        request = executor_request(call, source, model_id, candidate.declaration, candidate.include)
        stream = executor_streams(source)
        reader = ResponsesStreamReader() if stream else None
        body = bytearray()

        async def feed(chunk: bytes) -> None:
            if reader is not None:
                await asyncio.to_thread(reader.feed, chunk)
            elif len(body) + len(chunk) > _service().EXECUTOR_RESPONSE_MAX_BYTES:
                raise ExecutorResponseRefused("modelHub.hostedTools.tooLarge")
            else:
                body.extend(chunk)

        async def admitted_now() -> ModelHubSourceConfig | None:
            if admission is not None:
                return await admission()
            final = await asyncio.to_thread(self._admitted_executor, slot, tool)
            return final.source if final is not None else None

        called = await self._hosted_upstream_call(
            source, model_id, request, stream=stream, deadline=deadline, feed=feed, admitted_now=admitted_now,
        )
        outcome = called.outcome if called is not None else None
        if (
            outcome is not None and outcome.http_status in {400, 422} and not outcome.stream_started
            and (plain := without_page_text(request)) is not None
        ):
            # Refused before an answer began. It may know the search and not the value only this request carries.
            request, reader = plain, ResponsesStreamReader()
            called = await self._hosted_upstream_call(
                source, model_id, request, stream=stream, deadline=deadline, feed=feed, admitted_now=admitted_now,
            )
        if called is None:
            return None
        source = called.source
        outcome = called.outcome
        failed = _executor_failure(outcome, say, refused=called.refused)
        protocol = source.protocol
        if reader is not None:
            result = await asyncio.to_thread(responses_result, tool, reader.readout, say, failed=failed)
        elif failed is not None:
            result = None
        else:
            # The bytearray itself goes to the worker: no copy of up to the response budget on the loop.
            parse = google_result if protocol == "google" else anthropic_result
            result = await asyncio.to_thread(parse, body, say)
        # The call's cost is the pricing module's, from what the meter saw and what the provider reported.
        counts, reported_usd = provider_charges(protocol, result.usage if result is not None else None)
        cost = self.hosted_call_cost(
            source, model_id, (tool,), usage=called.usage, counts=counts, reported_usd=reported_usd,
        )
        if outcome is not None and tool in outcome.hosted_tools and result is not None and result.record["status"] == "completed":
            # A proxy call is a native call on the executor Source: the same positive evidence (§3.2).
            await self.record_hosted_success(source, model_id, tool, "executor", engine_release=outcome.engine_release)
        # A response that broke a bound reached nothing of Vibey's, so it is a failure before output here (§6
        # step 4): the next candidate is tried. A timeout spent the chain's one deadline.
        moves_on = called.refused is not None
        if (
            outcome is not None and outcome.kind is not RawOutcomeKind.SUCCESS
            and called.refused is None and not called.timed_out
        ):
            moves_on = await self._executor_moves_on(source, model_id, tool, request, outcome)
        if slot.preferred:
            # The turn's own Source is tried first; any failure or empty answer falls back to the user's saved search
            # order instead of ending the call.
            if result is None or result.record["status"] != "completed":
                moves_on = True
            elif protocol == "openai_responses" and not any(found.get("snippet") for found in result.record["sources"]):
                moves_on = True  # Addresses alone are what it forgets by itself.
            if (
                protocol == "openai_responses" and outcome is not None and not outcome.stream_started
                and outcome.http_status in {400, 404, 405, 422}
            ):
                # It does not take this request at all: from the next turn on its model searches by itself, as before.
                self._searches_itself.add(identity_digest(source))
                logger.info("Model Hub leaves searching to the model itself: source=%s status=%s", source.id, outcome.http_status)
        return _ExecutorAttempt(
            source=source,
            model_id=model_id,
            record=(
                result.record if result is not None
                else failed_record(failed or failure(say, "modelHub.hostedTools.unreadable"))
            ),
            cost=cost,
            billable=called.billable,
            moves_on=moves_on,
        )

    async def _hosted_upstream_call(
        self,
        source: ModelHubSourceConfig,
        model_id: str,
        request: ModelHubRequest,
        *,
        stream: bool,
        deadline: float,
        feed: Callable[[bytes], Awaitable[None]],
        admitted_now: Callable[[], Awaitable[ModelHubSourceConfig | None]],
    ) -> _HostedUpstreamCall | None:
        """One upstream call a hosted tool makes on its own behalf; None when it was never admitted.

        ``admitted_now`` admits the call again on the snapshot it is made on,
        under the mutation lock. ``feed`` takes the response as it arrives and
        raises ``ExecutorResponseRefused`` when it breaks a bound. The call is
        metered on its Source however it ends, and it never settles Source
        health: it is a tool call, not the turn's model hop.
        """

        handle = None
        cancelled_observed: ProtocolSSEState | None = None
        outcome: RawCallOutcome | None = None
        admitted = False
        refused: str | None = None

        async def invoke() -> None:
            nonlocal handle, outcome, admitted, refused, cancelled_observed, source
            while True:
                await self._prepare_engine_for_demand()
                await self._mutation_lock.acquire()
                held = True

                def release_owner() -> None:
                    nonlocal held
                    if held:
                        held = False
                        self._mutation_lock.release()

                def on_admitted() -> None:
                    nonlocal admitted
                    admitted = True
                    release_owner()

                try:
                    # Admitted again on the snapshot the call is made on, under the lock. The call and
                    # everything it reports (billing, cost, the Source's name) follow that snapshot.
                    final = await admitted_now()
                    if final is None:
                        return
                    source = final
                    if not self._engine_synced:
                        continue
                    try:
                        handle = await self._engine_call(self.adapter.invoke(
                            source.id, model_id, request, stream, "vibey", on_admitted=on_admitted,
                        ))
                    except InvokeCancelledError as cancelled_early:
                        # Cancelled after admission, before a handle: the wire
                        # facts already observed are still billed, so still metered.
                        cancelled_observed = cancelled_early.observed
                        # Raised as a plain cancellation: the deadline converts
                        # only that into its timeout, and any other canceller
                        # reads it as its own.
                        raise asyncio.CancelledError() from None
                    break
                finally:
                    release_owner()
            if handle.stream is not None:
                try:
                    async for chunk in handle.stream:
                        await feed(chunk)
                except ExecutorResponseRefused as broken:
                    # The response broke a bound: the call failed, and nothing more
                    # of it is read. Its usage is still metered, from the outcome
                    # when the call already has one (a buffered response does).
                    refused = broken.key
                    await self._engine_call(handle.close_stream())
                    if handle.outcome_available:
                        outcome = await self._engine_call(handle.outcome())
                    return
            outcome = await self._engine_call(handle.outcome())

        async def settle() -> None:
            # The call ended now; a slow close must not move its usage to a later slice.
            ended_at = self.now()
            try:
                if handle is not None:
                    # Bounded like the gateway's own teardown: a stuck close must
                    # not hold the call past its deadline or the gateway's shutdown.
                    await asyncio.wait_for(handle.close_stream(), timeout=_service().ENGINE_TRANSPORT_TIMEOUT_SECONDS)
            except (asyncio.TimeoutError, Exception):
                logger.warning("Model Hub hosted-tool call stream did not close cleanly", exc_info=True)
            finally:
                if handle is not None or cancelled_observed is not None:
                    await self._meter_call(
                        source_id=source.id,
                        model_id=model_id,
                        outcome=outcome,
                        observed=handle.observed if handle is not None else cancelled_observed,
                        at=ended_at,
                    )

        timed_out = False
        try:
            await asyncio.wait_for(invoke(), timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
        except asyncio.TimeoutError:
            timed_out = True
            if admitted:
                outcome = RawCallOutcome(
                    kind=RawOutcomeKind.TIMEOUT, http_status=None, error_code=None, redacted_message=None,
                    stream_started=False, model_id=model_id, source_id=source.id,
                )
        except ModelHubError as error:
            if not admitted:
                logger.info("Model Hub hosted-tool call was not reached: %s", error.code)
                return None
            outcome = RawCallOutcome(
                kind=RawOutcomeKind.NETWORK_ERROR, http_status=None, error_code=error.code, redacted_message=None,
                stream_started=False, model_id=model_id, source_id=source.id,
            )
        finally:
            # A known outcome belongs to the call even if its caller leaves:
            # drain the bounded settlement before propagating cancellation.
            settlement = asyncio.create_task(settle())
            try:
                await _service().asyncio.shield(settlement)
            except asyncio.CancelledError as cancelled:
                try:
                    await await_owned_task(settlement)
                except BaseException:
                    pass
                raise cancelled
        if not admitted:
            return None
        usage = _service()._call_usage(outcome, handle.observed if handle is not None else cancelled_observed)
        return _HostedUpstreamCall(
            source=source,
            outcome=outcome,
            refused=refused,
            timed_out=timed_out,
            usage=usage,
            # A call that produced nothing and reported no tokens was not billed.
            billable=usage is not None or (
                outcome is not None and (outcome.stream_started or outcome.kind is RawOutcomeKind.SUCCESS)
            ),
        )

    async def _executor_moves_on(
        self,
        source: ModelHubSourceConfig,
        model_id: str,
        tool: str,
        request: ModelHubRequest,
        outcome: RawCallOutcome,
    ) -> bool:
        """Whether a failed executor call passes the search to the next candidate (§6 step 4).

        Nothing reaches Vibey until the chain returns, so a failure mid-response
        counts as before output here. A narrow rule's refusal records its
        evidence, as on any hop. A refusal of the executor model (the Source
        does not serve it) skips the Source for this call only: it names the
        model, not the tool, so it is no evidence about the tool (§6 step 4).
        """

        learned = await self._learn_capability_evidence(source, model_id, request, outcome)
        if learned is not None and learned.feature.kind == "hosted_tool":
            return True
        if not outcome.stream_started and names_model_refusal(outcome):
            if any(model.id == model_id and model.provenance == "discovered" for model in source.models):
                # An executor runs only on a model its Source lists, so the
                # listing may be stale: mark it for the schedule (#2682). A
                # manual row is the user's, and only they remove it.
                self.mark_stale_listing(source, model_id)
            return True
        decision = _service().classify_outcome(replace(outcome, stream_started=False))
        return decision.action in {"fallback", "refresh"}

    def freeze_turn_hosted_tools(
        self, config: ModelHubConfig, *, session_id: str | None = None, turn_id: str | None = None,
        primary_source_id: str | None = None, primary_model_id: str | None = None,
    ) -> TurnHostedTools:
        """First-resolution snapshot; a Session lookup is needed only when the policy includes it."""
        from core.services.sessions import source_filter_session_eligible

        active = False
        policy = hosted_tool_setting(config, "web_search").effective_source_filter
        if policy.includes(session_id):
            with _service().get_cached_sqlite_engine().connect() as conn:
                active = source_filter_session_eligible(conn, session_id)
        rewrite = None
        if active and session_id and policy.effective_mode == "simple":
            rewrite = RewriteRunner(policy.simple, session_id, turn_id, self.source_filter_hooks.gateway)
        return freeze_turn_tools(
            config, evidence=self.hosted_evidence(), spec_for=_service().hosted_tool_spec, source_filter=active,
            rewrite=rewrite, primary_source_id=primary_source_id, primary_model_id=primary_model_id,
        )

    def hosted_tools_for_hop(
        self, source: ModelHubSourceConfig, model_id: str, turn: TurnHostedTools,
    ) -> dict:
        """``HopResolution.hosted_tools`` for a hop of a Vibey turn served by this Source and model."""

        return _service().hop_hosted_tools(turn, source, model_id, evidence=self.hosted_evidence(), spec_for=_service().hosted_tool_spec)


__all__ = [
    "_ExecutorAttempt",
    "_HostedUpstreamCall",
    "_ModelHubHostedToolsMixin",
    "_cost_payload",
    "_executor_failure",
]
