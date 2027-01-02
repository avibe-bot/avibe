"""Loopback HTTP gateway that applies Model Hub resolution to live turns."""

from __future__ import annotations

import asyncio
import errno
import functools
import json
import logging
import math
import secrets
import socket
import tempfile
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, BinaryIO, Final, Optional

import aiohttp
from aiohttp import web
from packaging.version import Version

from config import paths
from config.v2_config import MODEL_HUB_BACKENDS
from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
from vibe.i18n import t as i18n_t

from .adapter import (
    ENGINE_TRANSPORT_TIMEOUT_SECONDS,
    InvokeHandle,
    RawCallOutcome,
    RawOutcomeKind,
)
from .async_owner import await_owned_task, run_owned_in_thread
from .classification import ResolutionDecision
from .provenance import (
    BoundedProvenanceStore,
    ENGINE_DOWN_TURN_OUTCOME,
    ENGINE_LOCKED_TURN_OUTCOME,
    GatewayTurnTerminalizer,
    HopOrigin,
    PROVENANCE_WRITE_COALESCE_SECONDS,
    PreparedGatewayRouteConflict,
    REQUEST_NONFALLBACK_TURN_OUTCOME,
    TurnOutcomeProjectionInput,
    TurnCorrelationRegistry,
    is_quota_cut_ending,
    produce_turn_outcome,
    project_turn_outcome_copy,
    render_turn_outcome_copy,
)
from core.anthropic_thread_errors import THREAD_RECOVERY_HEADER

from .hosted_admission import PIN_MODEL_HEADER, PIN_SOURCE_HEADER, PIN_UNAVAILABLE_CODE, THREAD_CALLS_HEADER, read_thread_calls, thread_mode
from .hosted_turn import TurnHostedTools
from .request import ModelHubRequest, OpeningTurn, VibeyStream, forwarded_caller_headers
from .native_refusal import NativeRefusal, PendingFirstBind
from .native_gateway import GRANT_HEADER, HANDBACK_HEADER, NativeGateway
from .retry import RECOVERY_EXHAUSTED_CODE, RECOVERY_EXHAUSTED_MESSAGE
from .resolver import parse_model_hub_timestamp
from .stream_wire import (
    ProtocolSSEState,
    ProtocolUsageReport,
    ServedTier,
    StreamTerminalOutcome,
    render_protocol_terminal_event,
    render_protocol_terminal_frame,
)
from .tool_names import (
    StreamingToolNameRewriter,
    rewrite_buffered_tool_names_file,
    translate_opencode_tool_names,
)
from .usage import BoundedUsageLedger, UsageWriter
from .service import (
    HandleSettlement,
    HandleTerminationOrigin,
    ModelHubError,
    ModelHubService,
    ResolvedInvocation,
)
from core.os_errors import local_error_detail


_MAX_REQUEST_BYTES: Final = 128 * 1024 * 1024
_BUFFERED_RESPONSE_MEMORY_BYTES: Final = 256 * 1024
_MAX_REPLAY_BUFFER_BYTES: Final = 128 * 1024 * 1024
_RESPONSE_CHUNK_BYTES: Final = 64 * 1024
# Claude Code aborts a stream whose response headers miss its first-byte window
# and treats a byte-silent body as stalled. Resolution can outlast both through
# recovery waits, Source failover, or an upstream that sends nothing before its
# first model output, so a Claude stream commits its headers once resolution is
# slow and then sends SSE comments, which carry no event, until it resolves.
# A commit also takes the HTTP status away: the CLI drops an unsupported beta or
# thinking.display and retries only on an HTTP 400 naming it, so a rejection in
# a committed stream fails the turn. Commit only shortly before the CLI's 300s
# default first-byte window for a non-Anthropic base URL, which Hub launches
# raise further; every faster resolution keeps its real status.
_EARLY_STREAM_COMMIT_SECONDS: Final = 240.0
# Below the CLI's 10s heartbeat so every tick observes bytes.
_STREAM_KEEPALIVE_SECONDS: Final = 5.0
_STREAM_KEEPALIVE_FRAME: Final = b": keepalive\n\n"
_SSE_RESPONSE_HEADERS: Final = {
    "Cache-Control": "no-store",
    "Content-Type": "text/event-stream",
    "X-Accel-Buffering": "no",
    "X-Content-Type-Options": "nosniff",
}
# The ending a local error response carries, so a stream whose headers already
# left can still deliver it as the protocol's terminal event.
_LOCAL_ENDING: Final = "model_hub_local_ending"
# A proxied hosted-tool call carries a few canonical arguments, never content.
_HOSTED_TOOL_REQUEST_MAX_BYTES: Final = 1024 * 1024
_SUPPORTED_PATHS: Final = frozenset(
    {
        "messages",
        "responses",
        "chat/completions",
    }
)
_REQUEST_PROTOCOLS: Final = {
    "messages": "anthropic",
    "responses": "openai_responses",
    "chat/completions": "openai_chat",
}
logger = logging.getLogger(__name__)


def _gateway_utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _response_origin_headers(carrier: ResolvedInvocation | ModelHubError) -> dict[str, str]:
    """Publish only this response's admitted producer, whichever carrier won.

    Local errors and native callers have no origin. Neither a primary snapshot,
    mutable config nor a preceding attempt can supply one on their behalf.
    """

    return carrier.origin.response_headers() if carrier.origin is not None else {}


def _rewind_and_measure(payload: BinaryIO) -> int:
    payload.seek(0, 2)
    size = payload.tell()
    payload.seek(0)
    return size


_CODEX_TURN_METADATA: Final = "x-codex-turn-metadata"
_OPENCODE_ROUTE_METADATA: Final = "x-avibe-opencode-route"
_CODEX_ROUTE_FIELDS: Final = ("avibe_route_id", "avibe_turn_id")


def _codex_request_metadata(raw: str | None) -> dict | None:
    """Read native request identity without inferring from active turns."""

    if raw is None:
        return None
    try:
        metadata = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(metadata, dict):
        return None
    route_id = metadata.get("avibe_route_id")
    turn_id = metadata.get("avibe_turn_id")
    if (
        not isinstance(route_id, str) or not route_id.strip() or not route_id.isascii()
        or not isinstance(turn_id, str) or (turn_id != "" and not turn_id.strip())
    ):
        return None
    return {key: metadata[key] for key in _CODEX_ROUTE_FIELDS}


# The turn a Vibey gateway request belongs to. Vibey sends it on every request
# from ``HopResolution.request_headers``: its credential answers for a route
# that the session's later turns reuse, so ownership is named, never inferred.
VIBEY_TURN_HEADER: Final = "x-avibe-turn-id"
_WHO_ASKS_SECONDS: Final = 2.0
# Process scopes of the per-run keys source filter hooks call models with (``hook_gateway_env``).
HOOK_SCOPE_PREFIX: Final = "source-filter-hook:"


async def _hook_request_refusal(request: web.Request) -> Optional[str]:
    """Why a source filter hook's key may not make this request, or None: plain chat completions only.

    A hook's model call must not search or fetch on its own (that would bypass the hooks, or recurse into them), so
    it declares function tools at most, and carries no pin or turn header.
    """

    if request.match_info.get("endpoint", "").strip("/") != "chat/completions":
        return "hook_endpoint_not_allowed"
    if any(header in request.headers for header in (PIN_SOURCE_HEADER, PIN_MODEL_HEADER, VIBEY_TURN_HEADER)):
        return "hook_request_not_allowed"
    try:
        raw = await request.read()
        payload = await asyncio.to_thread(lambda: json.loads(raw.decode(request.charset or "utf-8")))
    except (ValueError, UnicodeDecodeError, RecursionError, web.HTTPException):
        # The usual request handling answers malformed bodies.
        return None
    if not isinstance(payload, dict):
        return None
    tools = payload.get("tools")
    if "web_search_options" in payload or (
        isinstance(tools, list) and any(not isinstance(tool, dict) or tool.get("type") != "function" for tool in tools)
    ):
        return "hook_tool_not_allowed"
    return None


def _request_metadata(backend: str, request: web.Request) -> dict | None:
    """The request identity a client carries beside its credential, if its backend carries one."""

    if backend == "codex":
        return _codex_request_metadata(request.headers.get(_CODEX_TURN_METADATA))
    if backend == "opencode":
        return _codex_request_metadata(
            request.headers.get(_OPENCODE_ROUTE_METADATA)
            or request.headers.get(_CODEX_TURN_METADATA)
        )
    if backend == "vibey":
        turn_id = request.headers.get(VIBEY_TURN_HEADER)
        return {"avibe_turn_id": turn_id} if turn_id else None
    return None


def _consume_codex_request_metadata(payload: dict, header: dict | None) -> bool:
    """Verify duplicate identity and keep private routing fields local."""

    client_metadata = payload.get("client_metadata")
    if not isinstance(client_metadata, dict) or _CODEX_TURN_METADATA not in client_metadata:
        return True
    raw = client_metadata[_CODEX_TURN_METADATA]
    try:
        metadata = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(metadata, dict):
        return False
    if any(key in metadata for key in _CODEX_ROUTE_FIELDS):
        if header is None or any(metadata.get(key) != header[key] for key in _CODEX_ROUTE_FIELDS):
            return False
        for key in _CODEX_ROUTE_FIELDS:
            metadata.pop(key)
        client_metadata[_CODEX_TURN_METADATA] = json.dumps(metadata, ensure_ascii=True)
    return True


@dataclass
class _StreamReplayAudit:
    """One closed-field record per matching failure, after its replacement settles."""

    delivered: str
    hosted: bool
    resent: bool = False
    outcome: str = "not_resent"

    def emit(self) -> None:
        logger.warning(
            "Responses transport failure text_delivered=%s hosted_tool_seen=%s resent=%s resend_outcome=%s",
            self.delivered, self.hosted, self.resent, self.outcome,
        )


@dataclass
class _TurnExecution:
    """Resources and settlement state owned by one gateway request boundary."""

    resolved: ResolvedInvocation | None = None
    thread_receipt: bool = False
    plain_thread_recovery: bool = False
    # Set the moment this gateway takes the upstream body, which is also the
    # moment it takes the call's metering from the resolver. Assigned before
    # anything downstream can fail, so it outlives every ending after it.
    handle: InvokeHandle | None = None
    settlement_task: asyncio.Task[tuple[RawCallOutcome | None, HandleSettlement]] | None = None
    settlement_origin: HandleTerminationOrigin | None = None
    settlement_recorded: bool = False
    terminal_fact_committed: bool = False
    rendered_turn_outcome: _RenderedTurnOutcome | None = None
    # The live stream tracker, published here so a boundary that ends the turn
    # without reaching the end of the chunk loop can still read the tokens the
    # upstream had already reported.
    wire_state: ProtocolSSEState | None = None
    # A buffered response is already classified by the engine before its body is
    # handed to this gateway. Keep that adapter-owned result instead of parsing
    # the same bytes a second time at a weaker lifecycle boundary.
    handle_outcome: RawCallOutcome | None = None
    # When the upstream body ended, published here for the same reason the two
    # facts above are: it is the instant the call belongs to, and everything after
    # it is bookkeeping whose duration is not the call's. A settlement that hangs
    # for a minute, or across local midnight, would otherwise move the row to a
    # day the vendor never billed.
    completed_at: datetime | None = None
    # The writer-owned task that persists this turn's row, and by its existence
    # the record that this turn has already been metered. A flag would only say
    # the write was started by something whose own death could still take it.
    usage_write: asyncio.Future[bool] | None = None
    # OpenCode owns its public tool names; the gateway may use collision-free
    # upstream aliases, but those names must never escape back to OpenCode.
    response_tool_aliases: Mapping[str, str] = field(default_factory=dict)
    # The downstream event stream once its headers left before resolution
    # finished. From then on every ending of this turn travels inside it.
    stream_response: web.StreamResponse | None = None
    # A large buffered JSON body whose headers have already left. A local disk
    # failure can no longer replace its HTTP status or append an SSE ending.
    buffered_response: web.StreamResponse | None = None
    # Only a fully private, settled body can authorize replay. A live prefix
    # transfers to downstream delivery together with the remaining iterator.
    live_prefix: BinaryIO | None = None
    buffered_stream: BinaryIO | None = None
    allow_buffered_replay: bool = False
    replay_audits: list[_StreamReplayAudit] = field(default_factory=list)
    vibey_stream: VibeyStream | None = None
    resend_audit: _StreamReplayAudit | None = None

    def next_attempt(self) -> None:
        """Retire a fully settled/metered discarded attempt without ending its request."""

        assert self.settlement_task is not None and self.settlement_task.done()
        assert not self.owes_metering and self.stream_response is None
        self.resolved = None
        self.handle = None
        self.settlement_task = None
        self.settlement_origin = None
        self.settlement_recorded = False
        self.terminal_fact_committed = False
        self.rendered_turn_outcome = None
        self.wire_state = None
        self.handle_outcome = None
        self.completed_at = None
        self.usage_write = None
        self.buffered_stream = None
        self.allow_buffered_replay = False

    @property
    def upstream_observation(self) -> ProtocolSSEState | None:
        """What the engine read of this body, from before it was ours to forward.

        Every other fact this turn holds is built from bytes this gateway has
        already pulled, and the pulling starts after the downstream response is
        prepared. The engine read the head of the same body to decide there was
        one and keeps reading as it yields, so its tracker answers in the window
        where ours does not exist yet and is never behind it afterwards.

        Which is what makes it the first thing both facts below ask. They used
        to ask the shapes this gateway builds, and each new ending that opened
        before those shapes existed cost a review round teaching one more fact
        to survive it.
        """

        return self.handle.observed if self.handle is not None else None

    @property
    def reported_usage(self) -> ProtocolUsageReport | None:
        """Tokens upstream reported for this turn, whichever shape it answered in.

        One owner for the question, because a boundary that ends the turn early
        cannot know which shape the response took — and a turn the vendor billed
        was billed in both.
        """

        upstream = self.upstream_observation
        if upstream is not None and upstream.usage is not None:
            return upstream.usage
        if self.wire_state is not None:
            return self.wire_state.usage
        if self.handle_outcome is not None:
            return self.handle_outcome.usage
        return None

    @property
    def reached_model(self) -> bool:
        """Whether this turn's upstream call was billed, whichever shape it took.

        Sibling of `reported_usage`, for the same reason and with the same owner:
        a boundary that ends the turn early cannot know which shape the response
        took. Leaving it to the endings meant each one answered in the vocabulary
        of the shape it happened to see — the boundary read a wire tracker a
        buffered turn never has, so a complete upstream body that reported no
        tokens counted as never having reached the model.

        The engine adapter classifies a buffered body before handing it over. A
        complete model answer is served there exactly as a stream that reached its
        terminal is; an error envelope reaches no model exactly as a stream that
        forwarded no output does. The gateway therefore retains that outcome
        instead of parsing the same bytes a second time.

        A streaming turn can still end before the gateway's wire tracker exists:
        the gateway adopts the body first, and only then prepares the downstream
        response and starts reading. The engine's live observation is asked first
        because it already exists in that window and stays at least as current as
        the gateway tracker afterwards.

        The adoption itself remains the floor, for a handle that tokenized no
        stream to hand over. It is an answer, not a guess: the engine hands this
        gateway a body only after the prelude observed the first model output, or
        for a call it had already completed upstream, and it keeps every other
        call to meter in the resolver. An adopted body is therefore a call the
        vendor billed, and `token_reports` staying at zero is how the ledger says
        nobody got to read its tokens.
        """

        upstream = self.upstream_observation
        if upstream is not None and upstream.reached_model:
            return True
        if self.wire_state is not None:
            return self.wire_state.reached_model
        if self.handle_outcome is not None:
            return (
                self.handle_outcome.kind is RawOutcomeKind.SUCCESS
                or self.handle_outcome.stream_started
            )
        return self.handle is not None

    @property
    def reported_tier(self) -> ServedTier | None:
        """The processing tier the response named, whichever shape it answered in and however it ended.

        The same owners in the same order as the usage report, because it is the
        rate those tokens are billed at.
        """

        for state in (self.upstream_observation, self.wire_state):
            if state is not None and state.served_tier is not None:
                return state.served_tier
        return self.handle_outcome.served_tier if self.handle_outcome is not None else None

    @property
    def served_tier(self) -> tuple[bool, ServedTier | None]:
        """Whether upstream served this call in full, and the processing tier its response named.

        Asked in the same order as the usage report: the engine's tracker, then
        this gateway's, then a buffered outcome. Only a served response says which
        tier ran; a call that failed or was cut says nothing about it.
        """

        for state in (self.upstream_observation, self.wire_state):
            if state is not None and state.terminal_outcome == "served":
                return True, state.served_tier
        if self.handle_outcome is not None and self.handle_outcome.kind is RawOutcomeKind.SUCCESS:
            return True, self.handle_outcome.served_tier
        return False, None

    @property
    def owes_metering(self) -> bool:
        """Whether a row for this turn is still owed to the ledger.

        Asked by the recorder, and by the boundary deciding whether an ending has
        anything left to do. Two readers, one answer: a boundary that asked
        "settled?" instead skipped the ending for a turn that was settled by force
        after its upstream call had already reported tokens, and the vendor billed
        that call either way.
        """

        if self.usage_write is not None or self.resolved is None:
            return False
        return self.reached_model or self.reported_usage is not None


@dataclass(frozen=True)
class _RenderedTurnOutcome:
    key: str | None
    message: str | None


class _SpoolReadError(OSError):
    """Local prefix storage failed independently of the live upstream."""


class _DownstreamDisconnected(ConnectionError):
    pass


@dataclass(eq=False)
class _OwnedGatewayRequest:
    task: asyncio.Task
    # None for a proxied hosted-tool call: a tool call, not the turn's model
    # hop, so it owns no provenance and no settlement.
    terminalizer: GatewayTurnTerminalizer | None
    execution: _TurnExecution | None
    done: asyncio.Future[None]


_UNREADABLE_CREDENTIAL_DETAIL_KEY = "modelHub.errors.credential_storage_unreadable"


def _local_credential_message_key(error: "ModelHubError") -> str | None:
    if error.code == "credential_storage_unavailable" and error.detail == _UNREADABLE_CREDENTIAL_DETAIL_KEY:
        return error.detail
    return None


class ModelHubTurnGateway:
    """Expose the controller-owned resolver to backend CLI HTTP clients."""

    def __init__(
        self,
        service: ModelHubService,
        *,
        correlation: Optional[TurnCorrelationRegistry] = None,
        usage: Optional[BoundedUsageLedger] = None,
        language_provider: Callable[[], str] | None = None,
        transport_timeout: float = ENGINE_TRANSPORT_TIMEOUT_SECONDS,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.service = service
        self._language_provider = language_provider or (lambda: "en")
        self._transport_timeout = transport_timeout
        # One clock per hub: the service already owns it, so a test that fixes the
        # service clock gets deterministic usage days without a second injection.
        self._now = now or getattr(service, "now", None) or _gateway_utc_now
        self._resource_leak_records: deque[tuple[str, str | None]] = deque(maxlen=100)
        if correlation is not None:
            self.correlation = correlation
        else:
            provenance_store = getattr(service, "provenance", None)
            if provenance_store is None:
                provenance_store = BoundedProvenanceStore(
                    paths.get_state_dir() / "model_hub_turn_provenance.json",
                    coalesce_seconds=PROVENANCE_WRITE_COALESCE_SECONDS,
                )
            self.correlation = TurnCorrelationRegistry(provenance_store)
        self.usage = (
            usage
            or getattr(service, "usage", None)
            or BoundedUsageLedger(
                paths.get_state_dir() / "model_hub_usage.json",
                now=self._now,
            )
        )
        # The service's writer whenever both write the same ledger, so one drain
        # covers both metering populations rather than one per population.
        service_writer = getattr(service, "usage_writer", None)
        self._usage_writer = (
            service_writer
            if isinstance(service_writer, UsageWriter) and service_writer.ledger is self.usage
            else UsageWriter(self.usage)
        )
        # Whether a person's message opened this Turn; the controller supplies it. Blocking, so off the loop.
        self.person_began_turn: Callable[[str], bool] | None = None
        self.turn_failed_before: Callable[[str, str, str], datetime | None] = lambda _turn_id, _backend, _model: None
        self._start_lock = asyncio.Lock()
        self._runner: web.AppRunner | None = None
        # Source filter hooks may call this gateway's models with a key minted for one run (``hook_gateway_env``).
        hooks = getattr(service, "_source_filter_hooks", None)
        if hooks is not None:
            hooks.gateway = self.hook_gateway_env
        correlation_store = getattr(self.correlation, "store", None)
        if (
            correlation_store is not None
            and getattr(service, "provenance", None) is correlation_store
        ):
            try:
                service.correlation = self.correlation
            except AttributeError:
                pass
        self._site: web.SockSite | None = None
        self._base_url: str | None = None
        self._turn_requests: dict[str, set[_OwnedGatewayRequest]] = {}
        self._turn_completions: dict[str, asyncio.Task[None]] = {}
        self._native = NativeGateway(self)

    async def admit_native_launch(self, launch, context, scope: str, turn: str) -> str | PendingFirstBind | NativeRefusal | None:
        """Offer the adapter a launch-only grant; an ordinary resolve or preview has no caller witness."""
        return await self._native.admit(launch, context, scope, turn)

    @contextmanager
    def _own_turn_request(self, terminalizer: GatewayTurnTerminalizer, execution: _TurnExecution):
        turn_id = terminalizer.turn_id
        if turn_id is None:
            yield
            return
        task = asyncio.current_task()
        assert task is not None
        owned = _OwnedGatewayRequest(task, terminalizer, execution, asyncio.get_running_loop().create_future())
        self._turn_requests.setdefault(turn_id, set()).add(owned)
        # Body attribution may release the identity armed from headers. That
        # request still routes, but the turn no longer owns its transport.
        terminalizer.on_attribution_released = lambda: self._release_turn_request(turn_id, owned)
        try:
            yield
        finally:
            terminalizer.on_attribution_released = None
            self._release_turn_request(turn_id, owned)

    @contextmanager
    def _own_turn_call(self, turn_id: str):
        """Own a proxied hosted-tool call by its turn, so stopping or finalizing the turn ends it too."""

        task = asyncio.current_task()
        assert task is not None
        owned = _OwnedGatewayRequest(task, None, None, asyncio.get_running_loop().create_future())
        self._turn_requests.setdefault(turn_id, set()).add(owned)
        try:
            yield
        finally:
            self._release_turn_request(turn_id, owned)

    def _release_turn_request(self, turn_id: str, owned: _OwnedGatewayRequest) -> None:
        requests = self._turn_requests.get(turn_id)
        if requests is not None:
            requests.discard(owned)
            if not requests:
                self._turn_requests.pop(turn_id, None)
        if not owned.done.done():
            owned.done.set_result(None)

    def finalize_turn(
        self,
        turn_id: str,
        *,
        settled_by: str | None,
        finish: Callable[[], None],
    ) -> asyncio.Task[None] | None:
        """Join the FSM boundary with every already-owned request boundary."""

        existing = self._turn_completions.get(turn_id)
        if existing is not None:
            return existing
        self.correlation.close_turn_admission(turn_id, settled_by=settled_by)
        self._native.finish(turn_id, canceled=settled_by != SETTLED_BY_TERMINAL_RESULT)
        if not self._turn_requests.get(turn_id):
            finish()
            return None

        async def complete() -> None:
            try:
                drain = asyncio.create_task(self._drain_turn_requests(
                    turn_id, cancel=settled_by != SETTLED_BY_TERMINAL_RESULT
                ))
                await await_owned_task(drain)
            finally:
                try:
                    finish()
                finally:
                    self._turn_completions.pop(turn_id, None)

        task = asyncio.create_task(complete(), name="model-hub-turn-finalization")
        self._turn_completions[turn_id] = task
        return task

    async def _drain_turn_requests(self, turn_id: str, *, cancel: bool = False) -> None:
        requests = tuple(self._turn_requests.get(turn_id, ()))
        if not requests:
            return
        if cancel:
            for owned in requests:
                owned.task.cancel()
        _, pending = await asyncio.wait(
            {owned.done for owned in requests}, timeout=self._transport_timeout
        )
        if not pending:
            return
        # Reuse the request boundary's cancellation/teardown budget. Waiting on
        # its completion signal includes terminalizer exit, not just attempts.
        pending = {future for future in pending if not future.done()}
        if not pending:
            return
        for owned in requests:
            if owned.done in pending:
                owned.task.cancel()
        _, pending = await asyncio.wait(pending, timeout=self._transport_timeout)
        for owned in requests:
            if owned.done not in pending or owned.done.done():
                continue
            if owned.terminalizer is None or owned.execution is None:
                # A hosted-tool call has no turn facts to settle; it was cancelled above.
                logger.error("Abandoned a Model Hub hosted-tool call after the engine transport deadline")
                self._release_turn_request(turn_id, owned)
                continue
            self._abandon_owned_task(
                owned.task, phase="request", terminalizer=owned.terminalizer, execution=owned.execution
            )
            # An abandoned worker cannot publish late facts into this or a
            # subsequent turn after the bounded owner has released its slot.
            owned.terminalizer.turn_id = None
            self._release_turn_request(turn_id, owned)

    @property
    def resource_leak_records(self) -> tuple[tuple[str, str | None], ...]:
        return tuple(self._resource_leak_records)

    def _abandon_owned_task(
        self,
        task: asyncio.Task,
        *,
        phase: str,
        terminalizer: GatewayTurnTerminalizer,
        execution: _TurnExecution,
    ) -> HandleSettlement | None:
        task.cancel()
        if phase == "settlement" and execution.settlement_task is not None:
            execution.settlement_task.cancel()
        self._resource_leak_records.append((phase, terminalizer.turn_id))
        logger.error(
            "Abandoned Model Hub turn resource after the engine transport deadline",
            extra={"phase": phase, "turn_id": terminalizer.turn_id},
        )
        if execution.settlement_recorded or execution.terminal_fact_committed:
            return None
        terminalizer.engine_down()
        execution.settlement_origin = "upstream_terminal"
        return HandleSettlement(
            outcome=None,
            decision=None,
            turn_outcome=ENGINE_DOWN_TURN_OUTCOME,
        )

    async def endpoint(
        self,
        backend: str,
        *,
        process_scope: Optional[str] = None,
        turn_id: Optional[str] = None,
        requested_model_id: Optional[str] = None,
        resolved_model_id: Optional[str] = None,
        source_id: Optional[str] = None,
        via_mapping: bool = False,
        gateway_request_model_id: Optional[str] = None,
        request_scoped: bool = False,
        primary_origin: HopOrigin | None = None,
        primary_identity: str | None = None,
        routing_effort: str | None = None,
        hosted_tools: TurnHostedTools | None = None,
        speed: str | None = None,
    ) -> tuple[str, str]:
        if backend not in MODEL_HUB_BACKENDS:
            raise ModelHubError("mapping_target_unavailable", status=409)
        if backend == "vibey" and turn_id:
            # The caller may read EOF before the previous handler's owned
            # teardown exits, and Vibey stops reading at the stream's terminal
            # event, which this gateway forwards before the upstream's EOF and
            # before it settles the call. Drain responses whose protocol terminal
            # was forwarded or whose upstream stream has ended, not live model
            # work: a next call that resolves to another Source (the last call
            # failed over) may only replace the turn's route once the previous
            # one is released. The wait is bounded; the registry still refuses
            # any remaining overlap.
            finishing = [
                owned.done for owned in self._turn_requests.get(turn_id, ())
                if owned.execution is not None
                and (
                    owned.execution.completed_at is not None
                    or (
                        owned.execution.wire_state is not None
                        and owned.execution.wire_state.terminal_outcome is not None
                    )
                    or owned.execution.settlement_recorded
                    or owned.execution.terminal_fact_committed
                )
            ]
            if finishing:
                await asyncio.wait(finishing, timeout=self._transport_timeout)
        scope = str(process_scope or "").strip() or f"{backend}:untracked"
        token = self.correlation.credentials(
            backend, scope, turn_id, request_scoped=request_scoped,
        )
        if requested_model_id and resolved_model_id and source_id:
            # Credential-bound clients carry their route in authentication.
            # Multiplexed Codex keeps authentication stable and carries this
            # route's handle on each request instead.
            try:
                route_token = self.correlation.prepare_gateway_turn(
                    backend=backend,
                    token=token,
                    turn_id=turn_id,
                    requested_model_id=requested_model_id,
                    resolved_model_id=resolved_model_id,
                    source_id=source_id,
                    via_mapping=via_mapping,
                    gateway_request_model_id=gateway_request_model_id,
                    primary_origin=primary_origin,
                    primary_identity=primary_identity,
                    routing_effort=routing_effort,
                    hosted_tools=hosted_tools,
                    speed=speed,
                )
            except PreparedGatewayRouteConflict:
                raise ModelHubError("mapping_target_unavailable", status=409) from None
            if not request_scoped:
                token = route_token
        await self._ensure_started()
        assert self._base_url is not None
        return f"{self._base_url}/{backend}", token

    @property
    def base_url(self) -> str | None:
        """Where this gateway listens, once something has started it."""
        return self._base_url

    @asynccontextmanager
    async def hook_gateway_env(self) -> AsyncIterator[dict[str, str]]:
        """A source filter hook's gateway address and a key that lives only while the hook runs.

        The key is an untracked Vibey credential of its own process scope: it names a Vibey menu model on
        ``chat/completions`` and nothing else (``_hook_request_refusal``); it owns no turn, so the hosted-tool
        endpoint refuses it, and it is retired when the hook ends.
        """

        scope = f"{HOOK_SCOPE_PREFIX}{secrets.token_hex(8)}"
        token = self.correlation.credentials("vibey", scope, None)
        try:
            await self._ensure_started()
            assert self._base_url is not None
            yield {"AVIBE_GATEWAY_URL": f"{self._base_url}/vibey/v1", "AVIBE_GATEWAY_KEY": token}
        finally:
            self.correlation.retire_scope("vibey", scope)

    async def close(self) -> None:
        self._native.close()
        runner = self._runner
        self._runner = None
        self._site = None
        self._base_url = None
        if self._turn_requests:
            await asyncio.gather(*(
                self._drain_turn_requests(turn_id, cancel=True)
                for turn_id in tuple(self._turn_requests)
            ))
        if runner is not None:
            await runner.cleanup()
        if self._turn_completions:
            await asyncio.gather(*(
                await_owned_task(task) for task in tuple(self._turn_completions.values())
            ))
        wake = getattr(self.correlation, "wake_all_settlement_waiters", None)
        if callable(wake):
            wake()
        # After the runner, so the handlers it cancels have queued their last
        # writes first. Bounded like every other owned drain: a ledger that
        # cannot be reached must not hold shutdown open.
        unfinished = await self._usage_writer.drain(timeout=self._transport_timeout)
        if unfinished:
            logger.warning(
                "Model Hub usage metering left %d write(s) unfinished at shutdown",
                unfinished,
            )
        provenance_store = getattr(self.correlation, "store", None)
        close_provenance = getattr(provenance_store, "close", None)
        if callable(close_provenance):
            await asyncio.to_thread(close_provenance)

    async def _ensure_started(self) -> None:
        if self._runner is not None:
            return
        async with self._start_lock:
            if self._runner is not None:
                return
            # Before 3.14, aiohttp's reader rejects at >= instead of >.
            # Compensate only there so our byte budget stays inclusive.
            client_max_size = _MAX_REQUEST_BYTES
            if Version(aiohttp.__version__).release < (3, 14):
                client_max_size += 1
            app = web.Application(client_max_size=client_max_size)
            app.router.add_get("/{backend}/v1/models", self._handle_models)
            app.router.add_post("/vibey/v1/responses/native", self._native.handle)
            # Before the catch-all model route, which would otherwise take it. A hop calls its hosted tools under
            # its own base URL (``vibey-hosted-tools.md`` §6): ``/v1``, or ``/v1beta`` on a ``google`` hop.
            for surface in ("v1", "v1beta"):
                app.router.add_post(f"/vibey/{surface}/hosted-tools/{{tool}}", self._handle_hosted_tool)
            app.router.add_post("/{backend}/v1/{endpoint:.*}", self._handle_request)
            app.router.add_post("/{backend}/v1beta/models/{google_action:.*}", self._handle_google_request)
            runner = web.AppRunner(
                app,
                access_log=None,
                handler_cancellation=True,
            )
            await runner.setup()
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            # On Windows SO_REUSEADDR lets another socket, even another user's,
            # bind this port and take the gateway's traffic; claim it exclusively
            # there, as control IPC does.
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                listener.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(128)
            listener.setblocking(False)
            site = web.SockSite(runner, listener)
            try:
                await site.start()
            except Exception:
                listener.close()
                await runner.cleanup()
                raise
            port = int(listener.getsockname()[1])
            self._runner = runner
            self._site = site
            self._base_url = f"http://127.0.0.1:{port}"

    def _authorized_token(self, request: web.Request, backend: str) -> Optional[str]:
        authorization = request.headers.get("Authorization", "")
        bearer = authorization[7:] if authorization.lower().startswith("bearer ") else ""
        api_key = request.headers.get("x-api-key", "")
        google_key = request.headers.get("x-goog-api-key", "") if "google_action" in request.match_info else ""
        for candidate in (bearer, api_key, google_key):
            if candidate and self.correlation.authenticates(backend, candidate):
                return candidate
        return None

    async def _handle_hosted_tool(self, request: web.Request) -> web.StreamResponse:
        """Run one hosted call for a live Vibey turn (``vibey-hosted-tools.md`` §6).

        Authenticated with the turn's gateway token and authorized by what the
        turn froze. Every outcome of a well-formed, authorized call is a 200
        carrying its canonical record; only a malformed call, or one its turn
        cannot make (``turn_not_live``, ``tool_not_enabled``), is an error
        status, and nothing runs.
        """

        def refused(status: int, code: str) -> web.Response:
            return web.json_response(
                {"type": "error", "error": {"type": code, "code": code}},
                status=status,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )

        token = self._authorized_token(request, "vibey")
        if token is None:
            return refused(401, "authentication_error")
        tool = request.match_info["tool"]

        def live_turn() -> tuple[str, TurnHostedTools | None] | None:
            return self.correlation.live_hosted_turn(
                backend="vibey", token=token, request_metadata=_request_metadata("vibey", request),
            )

        # A turn that admits no more work is answered first, before its body is read.
        if live_turn() is None:
            return refused(409, "turn_not_live")
        if (
            request.headers.get("Content-Encoding", "identity").strip().lower() not in {"", "identity"}
            or request.content_length is None
            or request.content_length > _HOSTED_TOOL_REQUEST_MAX_BYTES
        ):
            return refused(400, "invalid_request_error")
        raw = await request.read()
        try:
            payload = await asyncio.to_thread(json.loads, raw)
        except (ValueError, RecursionError):
            return refused(400, "invalid_request_error")
        # Checked again and owned with no await between them: once admitted, the
        # call belongs to its turn, and stopping or finalizing the turn ends it.
        live = live_turn()
        if live is None:
            return refused(409, "turn_not_live")
        try:
            with self._own_turn_call(live[0]):
                # Only what the caller's live turn froze may run.
                language = self._language_provider() or "en"
                result = await self.service.run_hosted_tool(tool, payload, turn=live[1], language=language)
        except ModelHubError as exc:
            return refused(exc.status, exc.code)
        body = await asyncio.to_thread(lambda: json.dumps(result).encode("utf-8"))
        return web.Response(
            body=body,
            content_type="application/json",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def _handle_models(self, request: web.Request) -> web.StreamResponse:
        backend = request.match_info["backend"]
        if self._authorized_token(request, backend) is None:
            return self._error_response(status=401, code="authentication_error")
        try:
            registered = await self.service.picker_registrations()
            models = await asyncio.to_thread(self.service.backend_catalog_models, backend, registered=registered)
        except ModelHubError as exc:
            return self._error_response(status=exc.status, code=exc.code)
        rows = [
            {
                "id": model["id"],
                "display_name": model.get("display_name") or model["id"],
                "type": "model",
                "created_at": "1970-01-01T00:00:00Z",
            }
            for model in models
            if model.get("routeable") is True
        ]
        return web.json_response(
            {
                "data": rows,
                "has_more": False,
                "first_id": rows[0]["id"] if rows else None,
                "last_id": rows[-1]["id"] if rows else None,
            },
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _handle_google_request(self, request: web.Request) -> web.StreamResponse:
        response = await self._handle_request(request)
        # Only locally rendered JSON endings need translation. This same
        # response already owns its status, retry metadata and admitted origin.
        # Streaming endings use the protocol taxonomy before committing bytes.
        if isinstance(response, web.Response) and not response.prepared and _LOCAL_ENDING in response:
            ending = response[_LOCAL_ENDING]
            response.text = json.dumps({
                "error": {
                    "code": response.status,
                    "status": {
                        400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED",
                        404: "NOT_FOUND", 409: "ABORTED", 413: "RESOURCE_EXHAUSTED",
                        422: "FAILED_PRECONDITION", 424: "FAILED_PRECONDITION",
                        429: "RESOURCE_EXHAUSTED", 503: "UNAVAILABLE", 504: "DEADLINE_EXCEEDED",
                    }.get(response.status, "INTERNAL"),
                    "message": ending.message,
                    "details": [{"reason": ending.key}],
                },
            })
        return response

    async def _handle_request(self, request: web.Request) -> web.StreamResponse:
        backend = request.match_info["backend"]
        token = self._authorized_token(request, backend)
        if token is None:
            return self._error_response(status=401, code="authentication_error")
        if GRANT_HEADER in request.headers:
            # A native capability on the ordinary path is never forwarded, even on an otherwise valid POST.
            return self._error_response(status=400, code="invalid_request_error")
        scope = self.correlation.credential_scope(backend, token) if backend == "vibey" else None
        if HANDBACK_HEADER in request.headers:
            if (backend != "vibey" or request.match_info.get("endpoint") != "responses"
                    or self._native.handback_for(request, token) is None):
                return self._handback_refused()
        elif scope is not None:
            self._native.ordinary(scope)
        if (scope or "").startswith(HOOK_SCOPE_PREFIX):
            refusal = await _hook_request_refusal(request)
            if refusal is not None:
                return self._error_response(status=403, code=refusal)
        terminalizer = self.correlation.gateway_terminalizer(
            backend=backend,
            token=token,
            request_metadata=_request_metadata(backend, request),
        )
        execution = _TurnExecution()
        with self._own_turn_request(terminalizer, execution), terminalizer:
            resources = AsyncExitStack()
            await resources.__aenter__()
            request_task = asyncio.create_task(
                self._run_request_turn(
                    request,
                    backend=backend,
                    terminalizer=terminalizer,
                    execution=execution,
                    resources=resources,
                )
            )
            exit_task: asyncio.Task[bool] | None = None
            try:
                try:
                    response = await asyncio.shield(request_task)
                    error: BaseException | None = None
                except Exception as caught:
                    response = None
                    error = caught
                exit_task = asyncio.create_task(
                    resources.__aexit__(
                        type(error) if error is not None else None,
                        error,
                        error.__traceback__ if error is not None else None,
                    )
                )
                exit_done, _pending = await asyncio.wait(
                    {exit_task},
                    timeout=self._transport_timeout,
                )
                if not exit_done:
                    timeout_settlement = self._abandon_owned_task(
                        exit_task,
                        phase="resource_teardown",
                        terminalizer=terminalizer,
                        execution=execution,
                    )
                    if timeout_settlement is not None:
                        self._commit_and_render_handle_settlement(
                            execution,
                            terminalizer,
                            timeout_settlement,
                        )
                else:
                    exit_task.result()
                if isinstance(error, _DownstreamDisconnected):
                    await self._settle_boundary_termination(
                        execution,
                        terminalizer,
                        termination_origin="downstream_cancel",
                    )
                    raise error
                if error is not None:
                    await self._settle_boundary_termination(
                        execution,
                        terminalizer,
                        termination_origin="upstream_terminal",
                    )
                    raise error
                assert response is not None
                return response
            except asyncio.CancelledError as cancelled:
                # Fact barrier: t0 resources -> t2 protocol terminal -> t3
                # close/finally -> t4 settlement/history -> t5 render -> t6 EOF.
                # Only the request is canceled. Owned teardown and settlement
                # are shielded and drained before this boundary re-raises.
                drain_deadline = asyncio.get_running_loop().time() + self._transport_timeout
                if not request_task.done():
                    request_task.cancel()
                while not request_task.done() and asyncio.get_running_loop().time() < drain_deadline:
                    with suppress(asyncio.CancelledError):
                        await asyncio.wait(
                            {request_task},
                            timeout=max(
                                0.0,
                                drain_deadline - asyncio.get_running_loop().time(),
                            ),
                        )
                if request_task.done():
                    with suppress(BaseException):
                        request_task.result()
                else:
                    timeout_settlement = self._abandon_owned_task(
                        request_task,
                        phase="request",
                        terminalizer=terminalizer,
                        execution=execution,
                    )
                    if timeout_settlement is not None:
                        self._commit_and_render_handle_settlement(
                            execution,
                            terminalizer,
                            timeout_settlement,
                        )
                if exit_task is None:
                    exit_task = asyncio.create_task(
                        resources.__aexit__(
                            asyncio.CancelledError,
                            cancelled,
                            cancelled.__traceback__,
                        )
                    )
                while not exit_task.done() and asyncio.get_running_loop().time() < drain_deadline:
                    with suppress(asyncio.CancelledError):
                        await asyncio.wait(
                            {exit_task},
                            timeout=max(
                                0.0,
                                drain_deadline - asyncio.get_running_loop().time(),
                            ),
                        )
                if exit_task.done():
                    with suppress(BaseException):
                        exit_task.result()
                else:
                    timeout_settlement = self._abandon_owned_task(
                        exit_task,
                        phase="resource_teardown",
                        terminalizer=terminalizer,
                        execution=execution,
                    )
                    if timeout_settlement is not None:
                        self._commit_and_render_handle_settlement(
                            execution,
                            terminalizer,
                            timeout_settlement,
                        )
                # Settle if unsettled, meter if unmetered — two debts, either one
                # worth the ending. Asking only about settlement dropped the row for
                # a call the upstream had already answered, because abandoning the
                # request above writes an engine-down terminal and that made the turn
                # settled. Asking about neither would be simpler still, but the
                # deadline is spent by the time we get here in exactly the case that
                # matters, and a task with no debt to discharge could not be drained
                # before it was abandoned — a resource leak recorded against a turn
                # that had nothing left to do.
                if not execution.settlement_recorded or execution.owes_metering:
                    settlement_task = asyncio.create_task(
                        self._settle_boundary_termination(
                            execution,
                            terminalizer,
                            termination_origin="downstream_cancel",
                        )
                    )
                    while not settlement_task.done() and asyncio.get_running_loop().time() < drain_deadline:
                        with suppress(asyncio.CancelledError):
                            await asyncio.wait(
                                {settlement_task},
                                timeout=max(
                                    0.0,
                                    drain_deadline - asyncio.get_running_loop().time(),
                                ),
                            )
                    if settlement_task.done():
                        settlement_task.result()
                    else:
                        timeout_settlement = self._abandon_owned_task(
                            settlement_task,
                            phase="settlement",
                            terminalizer=terminalizer,
                            execution=execution,
                        )
                        if timeout_settlement is not None:
                            self._commit_and_render_handle_settlement(
                                execution,
                                terminalizer,
                                timeout_settlement,
                            )
                if execution.resend_audit is not None and execution.resend_audit.resent:
                    execution.resend_audit.outcome = "canceled"
                raise cancelled
            finally:
                for audit in execution.replay_audits:
                    audit.emit()

    def _opening_turn(self, turn_id: str | None) -> OpeningTurn | None:
        if turn_id is None or self.person_began_turn is None:
            return None

        async def ask(question: Callable[..., Any], *about: str) -> Any:
            # Without a quick answer it is No: the request ends as it would have without the question.
            try:
                return await asyncio.wait_for(asyncio.to_thread(question, turn_id, *about), _WHO_ASKS_SECONDS)
            except Exception:
                logger.warning("Could not ask the chat about a Turn that was turned away", exc_info=True)
                return None

        return OpeningTurn(
            functools.partial(self.correlation.turn_opened_at, turn_id),
            functools.partial(ask, self.person_began_turn), functools.partial(ask, self.turn_failed_before),
        )

    async def _run_request_turn(
        self,
        request: web.Request,
        *,
        backend: str,
        terminalizer: GatewayTurnTerminalizer,
        execution: _TurnExecution,
        resources: AsyncExitStack,
    ) -> web.StreamResponse:
        endpoint = request.match_info.get("endpoint", "").strip("/")
        google_action = request.match_info.get("google_action")
        google_model, _, google_method = (google_action or "").rpartition(":")
        google_request = google_action is not None
        supported_path = (
            bool(google_model) and google_method in {"generateContent", "streamGenerateContent"}
            if google_request else endpoint in _SUPPORTED_PATHS
        )
        if backend not in MODEL_HUB_BACKENDS or not supported_path:
            terminalizer.fail("protocol_error")
            return self._terminal_error_response(
                execution,
                terminalizer,
                status=404,
                code="not_found_error",
                turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
            )
        try:
            # ``request.json`` without its decode and parse on the loop: a turn's
            # body is up to tens of MB. Read limits and errors are unchanged.
            raw = await request.read()
            payload = await run_owned_in_thread(lambda: json.loads(raw.decode(request.charset or "utf-8")))
            # Last body read (including the hook preflight). aiohttp also holds the
            # bytes on the request, which lives until the downstream stream closes.
            if getattr(request, "_read_bytes", None) is raw:
                request._read_bytes = None
            raw = b""
        except web.HTTPRequestEntityTooLarge:
            terminalizer.fail("invalid_parameter")
            return self._terminal_error_response(
                execution,
                terminalizer,
                status=413,
                code="request_too_large",
                turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
            )
        except (json.JSONDecodeError, UnicodeDecodeError):
            terminalizer.fail("invalid_parameter")
            return self._terminal_error_response(
                execution,
                terminalizer,
                status=400,
                code="invalid_request_error",
                turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
            )
        if not isinstance(payload, dict):
            terminalizer.fail("invalid_parameter")
            return self._terminal_error_response(
                execution,
                terminalizer,
                status=400,
                code="invalid_request_error",
                turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
            )
        if backend == "codex" and not _consume_codex_request_metadata(
            payload, _codex_request_metadata(request.headers.get(_CODEX_TURN_METADATA)),
        ):
            terminalizer.fail("invalid_parameter")
            return self._terminal_error_response(
                execution,
                terminalizer,
                status=400,
                code="invalid_request_error",
                turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
            )
        model_id = google_model if google_request else payload.get("model")
        stream = google_method == "streamGenerateContent" if google_request else payload.get("stream", False)
        if google_request and (
            "model" in payload or "stream" in payload
            or any(
                value != "sse" or not stream
                for name in ("alt", "$alt") for value in request.query.getall(name, [])
            )
        ):
            terminalizer.fail("invalid_parameter")
            return self._terminal_error_response(
                execution, terminalizer, status=400, code="invalid_request_error",
                turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
            )
        pin_source_id = request.headers.get(PIN_SOURCE_HEADER) if backend == "vibey" else None
        pin_model_id = request.headers.get(PIN_MODEL_HEADER) if backend == "vibey" else None
        if (
            not isinstance(model_id, str) or not model_id or not isinstance(stream, bool)
            or pin_source_id == "" or pin_model_id == "" or (pin_model_id is not None and pin_source_id is None)
        ):
            terminalizer.fail("invalid_parameter")
            return self._terminal_error_response(
                execution,
                terminalizer,
                status=400,
                code="invalid_request_error",
                turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
            )
        thread_calls = frozenset()
        execution.thread_receipt = bool(pin_source_id and endpoint == "messages" and thread_mode(payload) in ("create", "continue"))
        recovery = request.headers.get(THREAD_RECOVERY_HEADER) if backend == "vibey" else None
        portable = stream and not pin_source_id and recovery == "portable"
        execution.plain_thread_recovery = bool(
            endpoint == "messages" and "thread" not in payload and (portable or (pin_source_id and recovery == "1"))
        )
        if pin_source_id and endpoint == "messages" and thread_mode(payload) == "continue":
            try:
                thread_calls = read_thread_calls(request.headers.get(THREAD_CALLS_HEADER, ""))
            except (ValueError, RecursionError):
                terminalizer.fail("invalid_parameter")
                return self._terminal_error_response(
                    execution,
                    terminalizer,
                    status=400,
                    code="invalid_request_error",
                    turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
                )
        resolution_model = terminalizer.resolution_model(model_id)
        if HANDBACK_HEADER in request.headers:
            # Ordinary calls can be routed without a live attribution. A full resend is
            # different: require the exact still-owned Turn after the body read and parse.
            if (not stream or payload.get("store") is not False
                    or not isinstance(payload.get("input"), list)
                    or payload.keys() & {"previous_response_id", "conversation"}
                    or not await self._native.take_handback(
                        request, self._authorized_token(request, backend), terminalizer.turn_id, model_id, resolution_model
                    )):
                terminalizer.hand_back()
                return self._handback_refused()
        if resolution_model is None:
            terminalizer.fail("protocol_error")
            return self._terminal_error_response(
                execution,
                terminalizer,
                status=409,
                code="mapping_target_unavailable",
                turn_outcome=REQUEST_NONFALLBACK_TURN_OUTCOME,
            )

        def observe_attempt(
            source_id: str,
            resolved_model_id: str,
            channel: str,
            via_mapping: bool,
            outcome: Optional[RawCallOutcome],
            decision,
            stripped_reasoning_efforts: tuple[str, ...],
            declared_reasoning_efforts: tuple[str, ...],
            origin: HopOrigin | None,
        ) -> None:
            if outcome is None or decision is None:
                if execution.resend_audit is not None:
                    execution.resend_audit.resent = True
                    execution.resend_audit.outcome = "failed"
                terminalizer.begin_attempt(
                    source_id=source_id,
                    resolved_model_id=resolved_model_id,
                    channel=channel,
                    via_mapping=via_mapping,
                    stripped_reasoning_efforts=stripped_reasoning_efforts,
                    declared_reasoning_efforts=declared_reasoning_efforts,
                    origin=origin,
                )
                return
            terminalizer.finish_attempt(
                outcome=outcome,
                decision=decision,
            )

        protocol = "google" if google_request else _REQUEST_PROTOCOLS[endpoint]
        buffer_responses = stream and protocol == "openai_responses" and self.service.recovery.window_seconds > 0
        commit_on_output = stream and protocol == "openai_responses" and backend != "opencode"
        replayed = False

        def adopt(resolved: ResolvedInvocation) -> None:
            # Own the body before buffering, health writes, or keepalive teardown
            # can be cancelled. Each callback closes only its captured handle.
            execution.resolved = resolved
            if resolved.handle is not None and resolved.handle.stream is not None:
                execution.handle = resolved.handle
                resources.push_async_callback(resolved.handle.close_stream)

        async def prepare_response(resolved: ResolvedInvocation) -> RawCallOutcome | None:
            nonlocal replayed
            adopt(resolved)
            if replayed or resolved.outcome is not None or execution.handle is None:
                return None
            prepared = await self._buffer_responses_stream(
                execution, terminalizer, resources, request_body=payload, commit_on_output=commit_on_output,
            )
            if prepared is None:
                return None
            outcome, settlement = prepared
            if settlement.decision is None or settlement.decision.action != "fallback":
                return None
            # The first partial text/tool calls never reached the consumer. Its
            # attempt has already settled and been metered, independently of
            # whatever the next route resolves to (including a local refusal).
            await run_owned_in_thread(execution.buffered_stream.close)
            if outcome.responses_transport_failure:
                execution.resend_audit = execution.replay_audits[-1]
            replayed = True
            execution.next_attempt()
            return outcome

        try:
            forwarded = forwarded_caller_headers(backend)
            caller_headers = {
                name.lower(): value for name, value in request.headers.items() if name.lower() in forwarded
            }
            if backend == "opencode" and protocol == "openai_chat":
                translation = translate_opencode_tool_names(payload)
                payload = translation.request
                execution.response_tool_aliases = translation.response_aliases
                del translation
            if backend == 'vibey' and stream:
                # A pinned or single-use handback cannot retry normally. Keep
                # its full patience instead of cutting a healthy slow answer.
                execution.vibey_stream = VibeyStream(patient=bool(pin_source_id or execution.plain_thread_recovery))
                origin = terminalizer.primary_origin
                execution.vibey_stream.watch_first_byte(origin.source if origin else None)
                if portable and execution.plain_thread_recovery and terminalizer.primary_origin:
                    execution.vibey_stream.last_source = terminalizer.primary_origin.source
            async with self._stream_kept_alive(request, execution, protocol=protocol, stream=stream):
                resolved = await self.service.resolve_with_recovery(
                    backend=backend,
                    model_id=resolution_model,
                    request=ModelHubRequest(
                        payload,
                        protocol=protocol,
                        buffer_responses=buffer_responses,
                        vibey_stream=execution.vibey_stream,
                        headers=caller_headers,
                        thread_calls=thread_calls,
                        plain_thread_recovery=execution.plain_thread_recovery,
                        primary_origin=terminalizer.primary_origin,
                        routing_effort=terminalizer.routing_effort,
                        pinned_hop=(
                            terminalizer.pinned_hop(pin_source_id, pin_model_id) if pin_source_id else None
                        ),
                        pin_identity_claim=(
                            functools.partial(
                                self.correlation.claim_pinned_identity, terminalizer.turn_id, pin_source_id,
                            )
                            if pin_source_id else None
                        ),
                        speed=self.correlation.turn_speed(terminalizer.turn_id),
                        opening_turn=self._opening_turn(terminalizer.turn_id),
                    ),
                    stream=stream,
                    supply_channel="hub",
                    attempt_observer=observe_attempt,
                    recovery_observer=terminalizer.update_recovery,
                    prepare_response=prepare_response if buffer_responses else None,
                )
                # Resolution owns all fallback hops, including the uncommitted Responses
                # replay above. Only now can we empty prepare_response's closure cell.
                payload = {}
                if execution.resolved is not resolved:
                    adopt(resolved)
        except ModelHubError as exc:
            if exc.code == PIN_UNAVAILABLE_CODE:
                # Never shown to the user: Vibey re-renders the request in
                # portable form and sends it again unpinned in this same turn.
                terminalizer.hand_back()
                error = {"type": "model_hub_pin_unavailable", "code": PIN_UNAVAILABLE_CODE}
                if "reason" in exc.data:
                    # Which hosted feature a narrow rule refused on the pinned hop.
                    error["reason"] = exc.data["reason"]
                response = web.json_response(
                    {"type": "error", "error": error},
                    status=409,
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                )
                if execution.thread_receipt and execution.vibey_stream:
                    response.headers.update(execution.vibey_stream.headers())
                    if exc.data.get("alternative") and terminalizer.primary_origin and pin_source_id == terminalizer.primary_origin.source:
                        response.headers[THREAD_RECOVERY_HEADER] = "portable"
                return response
            turn_outcome = exc.turn_outcome
            if turn_outcome is None and exc.code == "engine_down":
                turn_outcome = ENGINE_DOWN_TURN_OUTCOME
            elif turn_outcome is None and exc.code == "model_unavailable":
                # A typed refusal with no attempt identity: never borrow the launch Source.
                turn_outcome = produce_turn_outcome("turn.model_unavailable", unavailable_model=resolution_model)
            locked = False
            if turn_outcome is not None and turn_outcome.discriminator == "engine_down":
                locked = await self.service.engine_locked()
                turn_outcome = replace(
                    ENGINE_LOCKED_TURN_OUTCOME if locked else turn_outcome, local_error_detail=exc.local_error_detail,
                )
                terminalizer.engine_down(local_error_detail=exc.local_error_detail)
            elif turn_outcome is not None and turn_outcome.outcome == "no_candidate" and exc.supply_state is not None:
                terminalizer.mark_no_candidate(exc.supply_state, exc.blockers)
            elif turn_outcome is REQUEST_NONFALLBACK_TURN_OUTCOME:
                # The resolver's local refusal (every Google hop skipped before
                # admission) is classified like this gateway's own refusals above.
                terminalizer.fail("protocol_error")
            if exc.code == RECOVERY_EXHAUSTED_CODE or locked:  # Asking again changes nothing, and every client would.
                rendered = self._commit_and_render_turn_outcome(execution, terminalizer, turn_outcome)
                message = RECOVERY_EXHAUSTED_MESSAGE
                if turn_outcome is not None and (locked or turn_outcome.quota_notice is not None) and rendered.message:
                    message = rendered.message
                # Native compatibility is keyed by the caller backend. Keep its
                # transport result separate from actual upstream provenance.
                ending = {
                    "type": RECOVERY_EXHAUSTED_CODE,
                    "code": RECOVERY_EXHAUSTED_CODE,
                    "message": message,
                }
                cause = exc.data.get("cause")
                if isinstance(cause, str) and backend == "vibey":
                    # The failure recovery waited out, so Vibey can name it instead of blaming the request. Nobody else
                    # reads it, and OpenCode asks again up to five times where "server_error" or "rate_limit" stands in a body.
                    ending["cause"] = cause
                    if turn_outcome is not None and is_quota_cut_ending(turn_outcome) and turn_outcome.quota_cut is not None:
                        ending["waits"] = True  # The chat waits for it and goes on by itself. Asked again, it would say so later.
                response = web.json_response(
                    {"type": "error", "error": ending},
                    status=400 if backend == "codex" else 424,
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                )
                response[_LOCAL_ENDING] = _RenderedTurnOutcome(RECOVERY_EXHAUSTED_CODE, message)
            else:
                response = self._terminal_error_response(
                    execution,
                    terminalizer,
                    status=exc.status,
                    code=exc.code,
                    turn_outcome=turn_outcome,
                    thread_fields=exc.data.get("thread_error_fields"),
                    message_key=_local_credential_message_key(exc),
                )
            response.headers.update(_response_origin_headers(exc))
            if execution.vibey_stream:
                response.headers.update(execution.vibey_stream.headers())
            return await self._through_committed_stream(execution, protocol, response)

        if execution.handle is not None and execution.settlement_task is None:
            # The execution boundary must own cleanup before an awaited health
            # write: cancellation here still settles and meters this handle.
            await self.service._observe_handle_recovery(
                resolved.source_id, resolved.settlement_generation, resolved.handle,
                backend=resolved.backend, model_id=resolved.requested_model_id, target_model_id=resolved.model_id,
            )
        return await self._through_committed_stream(
            execution,
            protocol,
            await self._resolved_response(
                request,
                resolved,
                protocol=protocol,
                stream=stream,
                terminalizer=terminalizer,
                execution=execution,
            ),
        )

    @asynccontextmanager
    async def _stream_kept_alive(
        self,
        request: web.Request,
        execution: _TurnExecution,
        *,
        protocol: str,
        stream: bool,
    ) -> AsyncIterator[None]:
        """Keep a Claude stream visibly alive while its resolution is slow.

        Codex and OpenCode key recovery handling on the HTTP status, so only
        Claude streams trade it for a connection kept alive. Resolution still
        runs in the caller with its own cancellation semantics; the keepalive
        only writes while it waits, and it has stopped before anything else
        writes to the response.
        """

        if execution.vibey_stream is not None:
            try:
                yield
            finally:
                execution.vibey_stream.stop_watching()
            return
        if not stream or protocol != "anthropic" or request.match_info["backend"] == "vibey":
            yield
            return
        resolution_ended = asyncio.get_running_loop().create_future()
        keepalive = asyncio.create_task(self._write_keepalive(request, execution, resolution_ended))
        try:
            yield
        finally:
            resolution_ended.set_result(None)
            await keepalive

    async def _write_keepalive(
        self,
        request: web.Request,
        execution: _TurnExecution,
        resolution_ended: asyncio.Future[None],
    ) -> None:
        delay = _EARLY_STREAM_COMMIT_SECONDS
        # A lost client cancels the request itself, and whatever writes next
        # reports the disconnect at its own boundary.
        with suppress(_DownstreamDisconnected):
            while not (await asyncio.wait({resolution_ended}, timeout=delay))[0]:
                delay = _STREAM_KEEPALIVE_SECONDS
                if execution.stream_response is None:
                    response = web.StreamResponse(status=200, headers=_SSE_RESPONSE_HEADERS)
                    await self._downstream_io(response.prepare(request))
                    execution.stream_response = response
                else:
                    await self._downstream_io(execution.stream_response.write(_STREAM_KEEPALIVE_FRAME))

    async def _through_committed_stream(
        self,
        execution: _TurnExecution,
        protocol: str,
        response: web.StreamResponse,
    ) -> web.StreamResponse:
        """Deliver a local ending inside a stream whose headers already left.

        The status line already promised an event stream, so the ending the
        response would have carried travels as the protocol's terminal event.
        """

        committed = execution.stream_response
        if committed is None or response is committed:
            return response
        ending = response.get(_LOCAL_ENDING)
        if ending is not None:
            frame = self._terminal_frame(protocol, ending.key, ending.message, ProtocolSSEState(protocol))
            await self._downstream_io(committed.write(frame))
        await self._downstream_io(committed.write_eof())
        return committed

    async def _buffer_responses_stream(
        self,
        execution: _TurnExecution,
        terminalizer: GatewayTurnTerminalizer,
        resources: AsyncExitStack,
        *,
        request_body: Mapping[str, Any],
        commit_on_output: bool,
    ) -> tuple[RawCallOutcome, HandleSettlement] | None:
        """Return a settled private attempt or hand the live producer to delivery."""

        handle = execution.handle
        assert handle is not None and handle.stream is not None
        # The production engine may already have read through the release
        # boundary. Its iterator owns that whole prelude, including the first
        # deliverable frame. Avoid spooling those bytes a second time.
        observed = execution.upstream_observation
        if commit_on_output and observed is not None and observed.responses_delivery_started:
            return None
        payload = tempfile.SpooledTemporaryFile(max_size=_BUFFERED_RESPONSE_MEMORY_BYTES)
        execution.buffered_stream = payload
        resources.push_async_callback(run_owned_in_thread, payload.close)
        wire_state = ProtocolSSEState("openai_responses")
        execution.wire_state = wire_state
        buffered_bytes = 0
        try:
            async for chunk in handle.stream:
                await wire_state.observe_async(chunk)
                buffered_bytes += len(chunk)
                if buffered_bytes > _MAX_REPLAY_BUFFER_BYTES:
                    raise OSError(errno.EFBIG, "Model Hub response replay buffer limit exceeded")
                await run_owned_in_thread(payload.write, chunk)
                if commit_on_output and wire_state.responses_delivery_started:
                    await run_owned_in_thread(payload.seek, 0)
                    execution.live_prefix = payload
                    execution.buffered_stream = None
                    return None
            execution.completed_at = self._now()
            # Match the bounded wire facts before the engine's display/code
            # sanitizers can elide an unknown code or normalize message text.
            # A root `type:error` selects the SSE envelope, not an error class.
            error_types = set(wire_state.error_type_candidates)
            if () in wire_state.error_envelope_paths:
                error_types.discard("error")
            # Only observed hosted execution counts, not an enabled declaration.
            # A stateful/background continuation is not a private, self-contained call.
            execution.allow_buffered_replay = (
                wire_state.responses_transport_failure
                and not wire_state.hosted_activity
                and not request_body.keys() & {"previous_response_id", "conversation"}
                and not request_body.get("background")
            ) or (
                wire_state.terminal_outcome == "failed_terminal"
                and wire_state.model_output_started
                and error_types | set(wire_state.error_code_candidates) == {"server_error"}
                and wire_state.error_message == "Our servers are currently overloaded. Please try again later."
            )
            outcome, settlement, _rendered = await self._settle_metered_turn(
                execution, terminalizer, termination_origin="upstream_terminal", defer_projection=True,
            )
            await run_owned_in_thread(payload.seek, 0)
        except OSError as exc:
            # A local spool failure is never a reason to replay the upstream.
            # Meter/settle its actual observation before reporting delivery loss.
            execution.allow_buffered_replay = False
            await self._settle_metered_turn(
                execution, terminalizer, termination_origin="local_delivery_failure", defer_projection=True,
            )
            raise ModelHubError(
                "engine_down", status=502, turn_outcome=ENGINE_DOWN_TURN_OUTCOME,
                local_error_detail=local_error_detail(exc),
            ) from exc
        assert outcome is not None and settlement is not None
        return outcome, settlement

    @staticmethod
    async def _read_buffered_stream(payload: BinaryIO) -> AsyncIterator[bytes]:
        try:
            while chunk := await run_owned_in_thread(payload.read, _RESPONSE_CHUNK_BYTES):
                yield chunk
        except OSError as exc:
            raise _SpoolReadError(*exc.args) from exc

    async def _resolved_response(
        self,
        request: web.Request,
        resolved: ResolvedInvocation,
        *,
        protocol: str,
        stream: bool,
        terminalizer: GatewayTurnTerminalizer,
        execution: _TurnExecution,
    ) -> web.StreamResponse:
        if resolved.supply_channel != "hub":
            return self._error_response(status=409, code="mode_switch_blocked")
        # Resolution crossed the engine's first-output barrier. A Responses
        # overload may have been discarded before this point; only the final
        # admitted producer supplies these downstream headers.
        origin_headers = _response_origin_headers(resolved)
        if execution.vibey_stream:
            origin_headers.update(execution.vibey_stream.headers())
        if resolved.outcome is not None:
            # A call that reached the resolver's own hands has already been
            # metered there; its body never becomes this gateway's to forward.
            response = self._outcome_response(resolved.outcome, thread_receipt=execution.thread_receipt)
            response.headers.update(origin_headers)
            return response
        handle = resolved.handle
        if handle is None or handle.stream is None:
            terminalizer.engine_down()
            response = self._terminal_error_response(
                execution,
                terminalizer,
                status=502,
                code="engine_down",
                turn_outcome=ENGINE_DOWN_TURN_OUTCOME,
            )
            response.headers.update(origin_headers)
            return response

        opaque_observer = None
        opaque_registry = getattr(self.service, "opaque_provenance", None)
        if opaque_registry is not None:
            opaque_observer = opaque_registry.begin_response(
                protocol,
                resolved.source_identity
                or (resolved.origin.identity if resolved.origin is not None else None),
            )
        if not stream:
            try:
                response = None
                with tempfile.SpooledTemporaryFile(max_size=_BUFFERED_RESPONSE_MEMORY_BYTES) as payload:
                    async for chunk in handle.stream:
                        await run_owned_in_thread(payload.write, chunk)
                    execution.completed_at = self._now()
                    outcome, settlement, _rendered = await self._settle_metered_turn(
                        execution, terminalizer, termination_origin="upstream_terminal",
                        defer_projection=True,
                    )
                    assert outcome is not None
                    assert settlement is not None
                    assert settlement.decision is not None
                    if settlement.decision.action == "return":
                        if opaque_observer is not None:
                            await run_owned_in_thread(payload.seek, 0)
                            await run_owned_in_thread(opaque_observer.observe_buffered, payload)
                            opaque_observer.finish(complete=True)
                        await run_owned_in_thread(payload.seek, 0)
                        rewritten_payload = await run_owned_in_thread(
                            rewrite_buffered_tool_names_file, payload, execution.response_tool_aliases,
                        )
                        response_payload = rewritten_payload or payload
                        try:
                            response_size = await run_owned_in_thread(_rewind_and_measure, response_payload)
                            if response_size <= _BUFFERED_RESPONSE_MEMORY_BYTES:
                                body = await run_owned_in_thread(response_payload.read)
                                response = web.Response(
                                    status=200, body=body, content_type="application/json",
                                    headers={
                                        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                        **origin_headers,
                                    },
                                )
                            else:
                                response = web.StreamResponse(
                                    status=200,
                                    headers={
                                        "Cache-Control": "no-store", "Content-Length": str(response_size),
                                        "Content-Type": "application/json", "X-Content-Type-Options": "nosniff",
                                        **origin_headers,
                                    },
                                )
                                await self._downstream_io(response.prepare(request))
                                execution.buffered_response = response
                                while chunk := await run_owned_in_thread(response_payload.read, _RESPONSE_CHUNK_BYTES):
                                    await self._downstream_io(response.write(chunk))
                        finally:
                            if rewritten_payload is not None:
                                await run_owned_in_thread(rewritten_payload.close)
            except OSError as exc:
                # The upstream result still owns usage and source health. Only
                # this gateway's delivery failed; publish that failure after
                # settling the real producer instead of rewriting its outcome.
                _outcome, _settlement, _rendered = await self._settle_metered_turn(
                    execution,
                    terminalizer,
                    termination_origin="upstream_terminal",
                    defer_projection=True,
                )
                detail = local_error_detail(exc)
                terminalizer.engine_down(local_error_detail=detail)
                failure = self._terminal_error_response(
                    execution, terminalizer, status=502, code="engine_down",
                    turn_outcome=replace(ENGINE_DOWN_TURN_OUTCOME, local_error_detail=detail),
                )
                if execution.buffered_response is not None:
                    # Content-Length exposes the truncated JSON to the caller.
                    # Do not send a second HTTP response after committed headers.
                    execution.buffered_response.force_close()
                    return execution.buffered_response
                failure.headers.update(origin_headers)
                return failure
            rendered = self._commit_and_render_handle_settlement(execution, terminalizer, settlement)
            if response is None:
                assert settlement.decision is not None
                response = self._outcome_response(
                    outcome,
                    error_code=settlement.decision.error_code,
                    thread_receipt=execution.thread_receipt,
                    status_override=(413 if execution.vibey_stream and outcome.http_status == 413
                                     and settlement.decision.error_code == "upstream_request_invalid"
                                     else settlement.decision.downstream_status),
                    rendered=rendered,
                )
                response.headers.update(origin_headers)
                return response
            if response is execution.buffered_response:
                await self._downstream_io(response.write_eof())
            return response

        response = execution.stream_response
        if response is None:
            response = web.StreamResponse(status=200, headers={**_SSE_RESPONSE_HEADERS, **origin_headers})
            await self._downstream_io(response.prepare(request))
        buffered = execution.buffered_stream
        # Track what actually leaves, not the already-complete spooled wire. A
        # disk read can fail between frames; only forwarded bytes may determine
        # whether a terminal is still owed or a partial frame needs invalidating.
        wire_state = ProtocolSSEState(protocol)
        execution.wire_state = wire_state

        async def delivery() -> AsyncIterator[bytes]:
            prefix = execution.live_prefix if execution.live_prefix is not None else buffered
            if prefix is not None:
                async for chunk in self._read_buffered_stream(prefix):
                    yield chunk
            if buffered is None:
                async for chunk in handle.stream:
                    yield chunk

        tool_name_rewriter = StreamingToolNameRewriter(execution.response_tool_aliases)
        rendered: _RenderedTurnOutcome | None = None
        opaque_committed = False
        try:
            async for chunk in delivery():
                if opaque_observer is not None and not opaque_committed:
                    await run_owned_in_thread(opaque_observer.feed, chunk)
                output_started_before = wire_state.model_output_started
                await wire_state.observe_async(chunk)
                if wire_state.model_output_started and not output_started_before:
                    terminalizer.mark_stream_started()
                if opaque_observer is not None and not opaque_committed and wire_state.terminal_outcome is not None:
                    # The protocol terminal is the completion visible to the
                    # native caller. Commit its provenance before forwarding that
                    # chunk; settlement/EOF may remain outstanding afterwards.
                    opaque_observer.finish(complete=wire_state.terminal_outcome == "served")
                    opaque_committed = True
                rewritten = tool_name_rewriter.feed(chunk)
                if rewritten:
                    await self._downstream_io(response.write(rewritten))
            trailing = tool_name_rewriter.finish()
            if trailing:
                await self._downstream_io(response.write(trailing))
        except _SpoolReadError as exc:
            if opaque_observer is not None and not opaque_committed:
                opaque_observer.finish(complete=False)
            # A private body has already settled. A live prefix still owns its
            # producer, including any usage observed before local delivery failed.
            if execution.live_prefix is not None:
                await self._settle_metered_turn(
                    execution, terminalizer, termination_origin="local_delivery_failure", defer_projection=True,
                )
            detail = local_error_detail(exc)
            terminalizer.engine_down(local_error_detail=detail)
            rendered = self._commit_and_render_turn_outcome(
                execution, terminalizer, replace(ENGINE_DOWN_TURN_OUTCOME, local_error_detail=detail),
            )
        else:
            if execution.completed_at is None:
                execution.completed_at = self._now()
            _outcome, _settlement, rendered = await self._settle_metered_turn(
                execution,
                terminalizer,
                termination_origin="upstream_terminal",
            )
            if opaque_observer is not None and not opaque_committed:
                opaque_observer.finish(
                    complete=(
                        _settlement is not None
                        and _settlement.decision is not None
                        and _settlement.decision.action == "return"
                    )
                )
        await self._write_stream_terminal_copy(
            response,
            protocol,
            rendered,
            wire_state,
            forwarded_terminal=wire_state.terminal_outcome,
        )
        await self._downstream_io(response.write_eof())
        return response

    async def _record_usage(self, execution: _TurnExecution) -> None:
        """Fold one forwarded upstream call into the usage ledger, best-effort.

        A call counts when it reached the model: either the hub returned upstream
        output downstream, or upstream reported usage for it — a vendor that
        reported tokens billed us even when the stream ended in an error. Calls
        that never reached the model already have their own surface in the
        resolution feed and source health, so counting them here would duplicate
        that concept.

        This is the gateway's half of metering, and it covers exactly the calls
        whose body the gateway forwards. A call the resolver consumed itself was
        already metered by ``ModelHubService._meter_call``, so no call is counted
        twice and none is missed.

        Sole metering owner for the boundary, and it takes only the turn. Several
        endings can reach it for one forwarded call — a stream that finished and
        then failed to flush, a disconnect that raced the terminal chunk — so the
        first ending to describe it wins and every later one is a no-op. One call
        is one request, whatever killed it.

        The no-op is `execution.owes_metering` rather than a condition spelled
        here, because an ending that has to decide whether to run at all asks the
        same question. Answering it in two places is how the abandonment path came
        to skip a billed call: it asked whether the turn was *settled*, which a
        forced terminal had already made true.

        Which is why no ending is asked what the call did. Both facts are read from
        the turn itself, so an ending is only ever a *when*, never a *what*: a
        boundary that ends the turn early sees one shape's evidence and cannot
        answer for the other, and every ending that answered locally answered
        differently. A future ending cannot get it wrong, because it has nothing to
        get wrong.

        The ledger read-modify-write is file I/O, so it runs off the event loop;
        metering is a report, never a control input, and a ledger failure must not
        change the turn the caller sees.

        Which also means the turn cannot own the write. `UsageWriter` accepts it
        into a memory-visible buffer synchronously and persists it independently.
        Nothing suspends between reading the facts and handing the write over,
        so cancellation can stop the turn but cannot take its accepted usage.

        Every ending calls this before it settles, and the completion instant is
        read from the turn rather than here. Both say the same thing: a metered call
        is the upstream call, and settlement, history, and rendering are bookkeeping
        that happens to follow it. Reading the clock here dated the row by when the
        bookkeeping got around to it — across local midnight, the wrong day — and
        settling first meant an ending that raised on the way through never reached
        this at all, for a call the vendor had already billed.
        """

        if not execution.owes_metering:
            return
        resolved = execution.resolved
        assert resolved is not None
        if resolved.fast_requested:
            # The response, not the request, says whether the fast tier ran: a
            # relay may drop the field or serve a standard tier (fast_mode.py).
            served, tier = execution.served_tier
            if served:
                self.service.fast_tier_observations.observe(resolved.source_id, resolved.model_id, tier == "fast")
        usage = execution.reported_usage
        execution.usage_write = self._usage_writer.record(
            source_id=resolved.source_id,
            model_id=resolved.model_id,
            usage=usage,
            at=execution.completed_at or self._now(),
            speed=execution.reported_tier,
        )

    async def _write_stream_terminal_copy(
        self,
        response: web.StreamResponse,
        protocol: str,
        rendered: _RenderedTurnOutcome | None,
        wire_state: ProtocolSSEState,
        *,
        forwarded_terminal: StreamTerminalOutcome | None,
    ) -> None:
        if rendered is None or forwarded_terminal is not None:
            return
        if rendered.key is None or rendered.message is None:
            return
        frame = self._terminal_frame(protocol, rendered.key, rendered.message, wire_state)
        await self._downstream_io(response.write(frame))

    @staticmethod
    def _terminal_frame(protocol: str, key: str, message: str, wire_state: ProtocolSSEState) -> bytes:
        frame_prefix = wire_state.invalidate_partial_frame()
        payload = json.dumps(
            render_protocol_terminal_event(
                protocol,
                key,
                message,
                wire_state.next_sequence_number,
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return frame_prefix + render_protocol_terminal_frame(protocol, payload)

    @staticmethod
    async def _downstream_io(operation):
        try:
            return await operation
        except (ConnectionResetError, BrokenPipeError) as exc:
            raise _DownstreamDisconnected(str(exc)) from exc

    async def _settle_metered_turn(
        self,
        execution: _TurnExecution,
        terminalizer: GatewayTurnTerminalizer,
        *,
        termination_origin: HandleTerminationOrigin,
        defer_projection: bool = False,
    ) -> tuple[RawCallOutcome | None, HandleSettlement | None, _RenderedTurnOutcome | None]:
        """End one turn: meter the call, then settle it, then commit what it was.

        One owner for the order, because the order is the whole property. Metering
        used to be each ending's own step, and every ending placed it after its
        bookkeeping — where a settlement that raised skipped it entirely, for a call
        the vendor had already billed. The settlement owner now captures the adapter
        outcome and records usage before service settlement can raise.

        Bookkeeping after metering is also why the recorder needs no ending to be
        careful. A settlement is a fact about a handle and the settlement owner
        rejects one without it, so a turn that failed before adopting a body has
        nothing to settle — and, having reached no model, nothing to meter either.
        The guard for that sits behind the recorder rather than in front of it,
        which is what makes "settled here" imply "metered here" for every ending
        there is and every ending there will be.

        Answers with all three facts so an ending can render its own response
        without settling a second time. An ending that arrives after the turn was
        already committed gets the committed rendering and no settlement, which is
        the same thing the projection choke would have handed it.

        A buffered response settles the producer before reading or rewriting its
        local bytes, but defers the Turn projection until those operations finish.
        It uses this same owner for metering and settlement, including failures.
        """

        if execution.settlement_recorded:
            return None, None, execution.rendered_turn_outcome
        if termination_origin == "upstream_terminal" and execution.handle is None:
            return None, None, execution.rendered_turn_outcome
        outcome, settlement = await self._settle_turn_handle(
            execution,
            terminalizer,
            termination_origin=termination_origin,
        )
        if defer_projection:
            return outcome, settlement, None
        rendered = self._commit_and_render_handle_settlement(
            execution,
            terminalizer,
            settlement,
        )
        return outcome, settlement, rendered

    async def _settle_boundary_termination(
        self,
        execution: _TurnExecution,
        terminalizer: GatewayTurnTerminalizer,
        *,
        termination_origin: HandleTerminationOrigin,
    ) -> None:
        """End a turn the boundary is ending, rather than the request path.

        A downstream disconnect can arrive after the upstream already answered, so
        the turn was billed even though the request path never reached its own
        ending. Which is the whole of what a boundary ending adds over that ending:
        it is a *when*, and the turn already holds every *what*.
        """

        await self._settle_metered_turn(
            execution,
            terminalizer,
            termination_origin=termination_origin,
        )
        if execution.settlement_origin == "downstream_cancel":
            terminalizer.mark_downstream_canceled()

    def _commit_and_render_handle_settlement(
        self,
        execution: _TurnExecution,
        terminalizer: GatewayTurnTerminalizer,
        settlement: HandleSettlement,
    ) -> _RenderedTurnOutcome | None:
        """Commit and render a handle settlement at the sole projection choke."""

        if execution.settlement_recorded:
            return execution.rendered_turn_outcome
        rendered = self._commit_and_render_turn_outcome(
            execution,
            terminalizer,
            settlement.turn_outcome,
            fallback_code=(settlement.decision.error_code if settlement.decision is not None else None),
        )
        return rendered

    def _commit_and_render_turn_outcome(
        self,
        execution: _TurnExecution,
        terminalizer: GatewayTurnTerminalizer,
        turn_outcome: TurnOutcomeProjectionInput | None,
        *,
        fallback_code: str | None = None,
        fallback_key: str | None = None,
    ) -> _RenderedTurnOutcome:
        """Commit terminal history before deriving any user-visible copy."""

        if execution.settlement_recorded:
            terminalizer.commit_exit()
            return execution.rendered_turn_outcome or _RenderedTurnOutcome(None, None)
        if turn_outcome is not None:
            terminalizer.record_turn_outcome(turn_outcome)
        else:
            terminalizer.commit_exit()
        language = self._language_provider() or "en"
        copy = project_turn_outcome_copy(turn_outcome) if turn_outcome is not None else None
        message = (
            render_turn_outcome_copy(turn_outcome, language, include_reset_time=False)
            if turn_outcome is not None
            else None
        )
        key = copy.key if copy is not None else None
        if fallback_code == "request_too_large":
            # Refine the local admission error without changing its turn outcome.
            key = "modelHub.errors.request_too_large"
            message = i18n_t(key, language, limit_mib=f"{_MAX_REQUEST_BYTES / (1024 * 1024):g}")
        elif message is None and (fallback_key is not None or fallback_code is not None):
            fallback_key = fallback_key or f"modelHub.errors.{fallback_code}"
            fallback_message = i18n_t(fallback_key, language)
            if fallback_message == fallback_key:
                fallback_key = "modelHub.errors.upstream_error"
                fallback_message = i18n_t(fallback_key, language)
            key = fallback_key
            message = fallback_message
        rendered = _RenderedTurnOutcome(key, message)
        execution.rendered_turn_outcome = rendered
        execution.settlement_recorded = True
        return rendered

    def _terminal_error_response(
        self,
        execution: _TurnExecution,
        terminalizer: GatewayTurnTerminalizer,
        *,
        status: int,
        code: str,
        turn_outcome: TurnOutcomeProjectionInput | None,
        thread_fields: dict | None = None,
        message_key: str | None = None,
    ) -> web.Response:
        rendered = self._commit_and_render_turn_outcome(
            execution,
            terminalizer,
            turn_outcome,
            fallback_code=code,
            fallback_key=message_key,
        )
        delay = self._cooldown_retry_delay(turn_outcome)
        if delay is not None and status == 409:
            status = 503
        facts = turn_outcome.supply_facts if turn_outcome is not None else None
        if status == 409 and facts is not None and facts.supply_state == "interrupted" and not facts.source:
            # No hop is cooling, so nothing clears this unattended, and every client replays a 409.
            status = 400 if facts.backend == "codex" else 424
        return self._error_response(
            status=status,
            code=code,
            rendered=rendered,
            thread_fields=thread_fields,
            retry_after=math.ceil(delay) if delay is not None else None,
        )

    def _cooldown_retry_delay(
        self,
        turn_outcome: TurnOutcomeProjectionInput | None,
    ) -> float | None:
        if turn_outcome is None or turn_outcome.outcome not in {"no_candidate", "exhausted"}:
            return None
        facts = turn_outcome.supply_facts
        if facts is None or facts.supply_state != "waiting" or not facts.retry_at:
            return None
        retry_at = parse_model_hub_timestamp(facts.retry_at)
        return max(0.0, (retry_at - self._now()).total_seconds())

    async def _settle_turn_handle(
        self,
        execution: _TurnExecution,
        terminalizer: GatewayTurnTerminalizer,
        *,
        termination_origin: HandleTerminationOrigin,
    ) -> tuple[RawCallOutcome | None, HandleSettlement]:
        if execution.settlement_task is None:
            execution.settlement_origin = termination_origin
            execution.settlement_task = asyncio.create_task(
                self._settle_consumed_handle(
                    execution,
                    execution.resolved,
                    execution.handle,
                    terminalizer,
                    termination_origin=termination_origin,
                )
            )
        return await asyncio.shield(execution.settlement_task)

    async def _settle_consumed_handle(
        self,
        execution: _TurnExecution,
        resolved: ResolvedInvocation | None,
        handle: InvokeHandle | None,
        terminalizer: GatewayTurnTerminalizer,
        *,
        termination_origin: HandleTerminationOrigin,
    ) -> tuple[RawCallOutcome | None, HandleSettlement]:
        """Route every handle terminal through the service settlement owner."""

        # Fact barrier: t0 resource acquisition -> t1 handle -> t2 protocol
        # terminal observation -> t3 close/finally commits outcome -> t4
        # settlement/history -> t5 render settlement -> t6 downstream EOF.
        if handle is not None:
            await handle.close_stream()
        if (
            termination_origin in {"downstream_cancel", "local_delivery_failure"}
            and handle is not None and handle.outcome_available
        ):
            # A producer outcome that became available during close owns history;
            # a downstream write/cancel after that barrier cannot rewrite it.
            termination_origin = "upstream_terminal"
            execution.settlement_origin = termination_origin
        outcome = await handle.outcome() if handle is not None and handle.outcome_available else None
        if outcome is not None and execution.plain_thread_recovery:
            outcome = replace(outcome, upstream_detail=None)
        execution.handle_outcome = outcome
        if outcome is not None:
            if outcome.responses_transport_failure:
                observation = handle.observed if handle is not None else None
                execution.replay_audits.append(_StreamReplayAudit(
                    # A private spool proves no surface could have received the text. A
                    # downstream write proves nothing about what the surface displayed.
                    "no" if execution.buffered_stream is not None else "unknown",
                    bool(observation and observation.hosted_activity),
                ))
            if execution.resend_audit is not None and outcome.kind == RawOutcomeKind.SUCCESS:
                execution.resend_audit.outcome = "succeeded"
        await self._record_usage(execution)

        def record_attempt(
            terminal_outcome: RawCallOutcome,
            decision: ResolutionDecision,
        ) -> None:
            terminalizer.finish_attempt(
                outcome=terminal_outcome,
                decision=decision,
            )
            execution.terminal_fact_committed = True

        settlement = await self.service.settle_handle_outcome(
            resolved,
            outcome,
            termination_origin=termination_origin,
            record_attempt=record_attempt,
            allow_buffered_replay=execution.allow_buffered_replay,
            record_quota_cut=terminalizer.record_quota_cut,
        )
        if termination_origin in {"downstream_cancel", "local_delivery_failure"}:
            return settlement.outcome, settlement
        assert settlement.outcome is not None
        assert settlement.decision is not None
        return settlement.outcome, settlement

    def _outcome_response(
        self,
        outcome: RawCallOutcome,
        *,
        error_code: Optional[str] = None,
        thread_receipt: bool = False,
        status_override: int | None = None,
        rendered: _RenderedTurnOutcome | None = None,
    ) -> web.Response:
        if outcome.kind == RawOutcomeKind.SUCCESS:
            return web.Response(status=200, body=b"{}", content_type="application/json")
        status = status_override or (
            outcome.http_status if outcome.http_status and 400 <= outcome.http_status <= 599 else 502
        )
        return self._error_response(
            status=status,
            code=error_code or outcome.error_code or "api_error",
            thread_fields=dict(outcome.thread_error_fields) if thread_receipt else None,
            rendered=rendered,
        )

    def _handback_refused(self) -> web.Response:
        """Avibe's own doubt whether this resend is still the Turn's. No provider was asked, so it is not called a refused
        request: the run asks again with a new right."""
        logger.warning("Model Hub did not admit a full resend of its own; the run asks again")
        return self._error_response(
            status=409, code="resend_not_admitted",
            rendered=_RenderedTurnOutcome("resend_not_admitted", "Avibe did not recognize its own resend."))

    def _error_response(
        self,
        *,
        status: int,
        code: str,
        rendered: _RenderedTurnOutcome | None = None,
        retry_after: int | None = None,
        thread_fields: dict | None = None,
    ) -> web.Response:
        language = self._language_provider() or "en"
        message = rendered.message if rendered is not None else None
        message_key = f"modelHub.errors.{code}"
        if message is None:
            message = i18n_t(message_key, language)
        if message == message_key:
            message = i18n_t("modelHub.errors.upstream_error", language)
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if retry_after is not None and status in {429, 503}:
            headers["Retry-After"] = str(max(1, retry_after))
        response = web.json_response(
            {
                "error": {
                    "type": code,
                    "code": code,
                    "message": message,
                    **({"details": {("upstream_error_type" if k == "error_type" else k): v for k, v in thread_fields.items()}} if thread_fields else {}),
                }
            },
            status=status,
            headers=headers,
        )
        response[_LOCAL_ENDING] = _RenderedTurnOutcome(code, message)
        return response
