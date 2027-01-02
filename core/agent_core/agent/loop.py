"""C-3 in-process agent loop; persistence precedes every committed-row event.

Queue semantics informed by Pi (MIT), packages/agent/src/agent-loop.ts, and the
bare-loop control experiment. This is an Avibe implementation, not a port.
With a ``ContextConfig`` the loop also applies C-9 before every model request:
clearing, the checkpoint turn, and the overflow ladder
(``agent-core-contracts/context.md``). The checkpoint turn is a side turn
(``agent-core-contracts/fork.md`` section 7), which ``Agent.side_turn`` runs.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import secrets
import time
from collections import deque
from contextlib import aclosing, asynccontextmanager, suppress
from copy import copy, deepcopy
from datetime import datetime, timezone
from dataclasses import asdict, dataclass, field, replace
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Literal, Mapping, Optional, Sequence, TypeVar

from core.agent_core.agent.checkpoint_work import Freeze, Step
from core.agent_core.agent.events import (
    AgentError,
    AgentEvent,
    AssistantTextDelta,
    AssistantThinkingDelta,
    CompactionFailed,
    CompactionFinished,
    CompactionStarted,
    ContextExhausted,
    ContextPart,
    ErrorOrigin,
    InputsSent,
    MessageCommitted,
    RunEnded,
    RunEndReason,
    RunStarted,
    SteerApplied,
    ToolFinished,
    ToolProgress,
    ToolStarted,
)
from core.agent_core.agent.hooks import (
    AgentInput,
    AlterArgs,
    AlterResult,
    Deny,
    End,
    Hooks,
    RunContext,
    RunOutcome,
    SkipTools,
    Snapshot,
)
from core.agent_core.agent.fork import (
    DREAMING,
    CheckpointDetail,
    Decision,
    Files,
    Folded,
    PolicyGate,
    SideReply,
    SideTurn,
    SideTurnResult,
)
from core.agent_core.agent.jobs import TrackingJobHost
from core.agent_core.agent.lifecycle import RunAborted as _Aborted, RunScope
from core.agent_core.agent.models import ModelRouter, ModelSelection, RetryPolicy
from core.agent_core.agent.outcome import OutcomeOwner
from core.agent_core.agent.preview import ContextTransition, RequestPreview
from core.agent_core.agent.state import HookStateError, state_representation
from core.agent_core.ai._common import endpoint_origin, native_hosted_tools, portable_endpoint, search_history_endpoint
from core.agent_core.ai import message_threads
from core.agent_core.ai.body_budget import BodyBudget
from core.agent_core.ai.errors import is_input_overflow
from core.agent_core.ai.image_recovery import ImageTrial
from core.agent_core.ai.preview import preview_wire_request
from core.agent_core.ai.provider import (
    Done,
    MediaLoader,
    ModelEndpoint,
    ModelRequest,
    ProviderError,
    Refusal,
    ThreadObservation,
    UnsupportedResume,
    TextDelta,
    ThinkingDelta,
)
from core.agent_core.ai.registry import sent_effort
from core.agent_core.cancel import CancelToken
from core.agent_core.cloning import clone_endpoint, clone_messages, clone_tool_spec
from core.agent_core.harness import refused as refusal_memory
from core.agent_core.harness.cache_detail import BASELINE_FIELDS
from core.agent_core.harness.cache_metrics import CacheTracker
from core.agent_core.harness.context import (
    CHECKPOINT_LENGTH_COOLDOWN_S,
    CHECKPOINT_MAX_TOKENS,
    CHECKPOINT_TRIM_NOTICE,
    CLEAR_SOFT_RATIO,
    DEFAULT_MAX_OUTPUT_TOKENS,
    INEFFECTIVE_RATIO,
    KEEP_IMAGE_BYTES,
    MAX_CONTEXT_IMAGES,
    MAX_CONTEXT_IMAGE_BYTES,
    UNPRODUCTIVE_CHECKPOINTS,
    MAX_BATCH_HALVINGS,
    MAX_ROLLS,
    PROMPT_VERSION,
    MEMO_FILE,
    MIND_CUT,
    MIND_CUT_UNSTORED,
    MIND_FILE,
    MIND_TEMPLATE,
    Anchor,
    Budget,
    CarriedSkill,
    ContextConfig,
    MemoItem,
    MemoList,
    StateRequest,
    add_usage,
    budget,
    budget_with_tokens,
    cache_cold,
    checkpoint_block,
    checkpoint_max_tokens,
    checkpoint_output_limit,
    checkpoint_repair,
    checkpoint_request,
    checkpoint_text,
    clear_edit,
    carry_skills,
    clearable_results,
    compaction_payload,
    fit_batch,
    fit_edit,
    fit_memo,
    fit_mind,
    fit_result,
    half_cut,
    borrowed_last_anchor,
    conversation_history,
    example_query,
    memo_budget,
    memo_item,
    with_placeholders,
    mind_revert,
    message_tokens,
    messages_tokens,
    normal_cut,
    notes_tokens,
    output_tokens,
    request_facts,
    request_image_stats,
    record_place,
    request_image_tokens,
    request_tokens,
    review_mind,
    rolling_cut,
    skill_candidates,
    summarized_to_seq,
    text_tokens,
    unit_tokens,
)
from core.agent_core.harness.projection import (
    is_conversation_reset,
    ContextView,
    ProjectionError,
    _borrowed_context_view,
    open_tool_calls,
    validate_message_append,
)
from core.agent_core.harness.store import ContextEntry, EntryKind, TranscriptStore
from core.agent_core.hosted_continuations import pending_hosted
from core.agent_core.messages import (
    AssistantMessage,
    Message,
    Origin,
    RefusalNotice,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
    has_reply,
    message_to_dict,
    text,
    usage_to_dict,
)
from core.agent_core.tools.agy_builtins import agy_builtin_result
from core.agent_core.tools.base import CallInstance, JobHost, Tool, ToolContext, ToolResult
from core.agent_input import format_harness_time
from core.loop_watchdog import model_stream_closed, model_stream_opened
from core.agent_core.tools.paths import read_in_worker, to_thread_joined

T = TypeVar("T")
logger = logging.getLogger(__name__)

_TRIM_NOTICE = UserMessage((text(CHECKPOINT_TRIM_NOTICE),))
#: The result of a call a hook's ``end`` or ``skip_tools`` settled without running it (C-3 section 3).
_SKIPPED = "[skipped by policy]"
#: Safe model-visible result for a provider tool call whose arguments failed strict JSON validation.
_MALFORMED_TOOL_CALL = "[tool call skipped: provider returned malformed JSON arguments; no tool was executed]"


class _Ended(Exception):
    pass


class ProviderProtocolViolation(ValueError):
    """A model response cannot be admitted to the canonical transcript."""


class UnsupportedModelRoute(ValueError):
    """The selected model cannot provide the tools required by the agent."""


class _Exhausted(Exception):
    """C-9 section 8 (d): the run stops ``context_exhausted``, saying what fills the context.

    ``kind`` is the error's (``_cause``): the part that is too large when measurement shows it (``input_too_large``,
    ``tool_output_too_large``, ``step_too_large``), else ``context_exhausted``, the conversation's length.
    """

    def __init__(self, limit: int, parts: tuple[ContextPart, ...], kind: str = "context_exhausted") -> None:
        self.limit, self.parts, self.kind = limit, parts, kind
        sizes = ", ".join(f"{part.name} ~{part.tokens}" for part in parts)
        super().__init__(f"The context does not fit the model's input limit of {limit} tokens: {sizes}.")


def _mind_text(files: Mapping[str, Optional[str]]) -> Optional[str]:
    """The mind a checkpoint turn left in mind.md, without the file's final newlines (C-9 section 6)."""
    text = files.get(MIND_FILE)
    return None if text is None else text.rstrip("\n")


def _cache_of(origin: Origin) -> tuple[str, str]:
    """The upstream prompt cache an origin's requests use: provider and model.

    Canonical response rows and served-hop metadata carry the credential-free Source identity, but this C-9 cache
    clock intentionally keys by provider/model. Same-provider/model Sources therefore share one clock; Model Hub cache
    overrides are route-wide rather than a claim of per-Source clocks.
    """
    return origin.provider, origin.model


def _silent_stop(message: AssistantMessage) -> bool:
    """Whether a normal stop contains no user-visible model content to preserve."""
    return all(
        isinstance(block, ThinkingBlock) or (isinstance(block, TextBlock) and not block.text.strip())
        for block in message.content
    )


async def _silent(*_: Any, **__: Any) -> None:
    """A side turn's emit: it shows nothing (C-10 section 7)."""


#: Below this much read for one request a model's own ``condense`` changes nothing: the system prompt, a checkpoint and the
#: kept tail come to about as much.
CONDENSE_FLOOR = 60_000
#: The fresh hops a run resolves to answer refusals before any output (``vibey-hosted-tools.md`` §3.5).
MAX_REFUSAL_RESOLVES = 2


# A v1 replay_refusal key disjoint from actual Source identities (sha256:...). An older reader
# ignores it rather than disabling *live* hosted exchanges or rejecting an unknown payload kind.
_SEARCH_HISTORY = "search-history:"


@dataclass
class _Refusals:
    """A run's refusals and changed-request recovery (``vibey-hosted-tools.md`` §3.5).

    Generic pin/opaque refusals require no output. Corroborated Anthropic search refusals may also replace an
    uncommitted partial: no client tool from that failed attempt has run, and its usage stays in the audit.
    A refusal is answered by a fresh hop, rendered normally: at most once per (Source, tool, aspect) a narrow hosted
    rule names, and at most ``MAX_REFUSAL_RESOLVES`` times in the run. Past a bound, or when a gateway hand-back's
    fresh hop is the refused one again, the request goes portable instead.

    A Source identity whose provider refused an opaque payload of a kind sends none of that kind again in this Session:
    ``opaque`` starts with the Session's earlier refusals (``replay_refusal`` rows), and each new one is answered once,
    then kept (``unsaved`` until the loop persists it). A refusal of a kind already demoted stands as the error.
    """

    ordinary_images: bool = False  # one reversion per run, outside the existing omission ladder
    image_retries: int = 0  # shared by the conversation, tool steps and any checkpoint in this run
    confirmed_images: dict[tuple, set[str]] = field(default_factory=dict)
    bodies: dict[tuple, BodyBudget] = field(default_factory=dict)
    resolves: int = 0
    rules: set[tuple[Optional[str], str, Optional[str]]] = field(default_factory=set)
    opaque: set[tuple[Optional[str], str]] = field(default_factory=set)
    unsaved: dict[Optional[str], list[str]] = field(default_factory=dict)
    search_history: set[Optional[str]] = field(default_factory=set)

    @classmethod
    def restored(cls, refused: frozenset[tuple[Optional[str], str]]) -> _Refusals:
        result = cls()
        for identity, kind in refused:
            if kind == "hosted" and identity and identity.startswith(_SEARCH_HISTORY):
                result.search_history.add(identity.removeprefix(_SEARCH_HISTORY))
            else:
                result.opaque.add((identity, kind))
        return result

    def answer(self, refusal: Refusal, trial: ImageTrial | None = None) -> Optional[Literal["resolve", "portable", "same"]]:
        """How the next attempt answers ``refusal``, counted; None when the refusal stands as the error."""
        if refusal.kind == "image":
            if trial and trial.switch and not self.ordinary_images:
                self.ordinary_images = True
                return "same"
            if self.image_retries >= 2:
                return None
            self.image_retries += 1
            return "same"
        # A pinned Hub request sees the named web_search/replay handback (409), not the upstream 400.
        # Preserve the handback's fresh resolution; its capability evidence is wire-version scoped.
        handback = (refusal.kind == "pin_unavailable" and refusal.tool == "web_search" and refusal.aspect == "replay")
        if refusal.kind == "search_history" or handback:
            identity = refusal.source_identity
            new_history = identity not in self.search_history
            self.search_history.add(identity)
            if new_history and identity and (handback or "hosted" in refusal.payloads):  # Not a guarded prefill trial.
                self.unsaved[_SEARCH_HISTORY + identity] = ["hosted"]
            if not handback:
                return "same" if new_history else None
        if refusal.kind == "opaque_refused":
            fresh = [kind for kind in refusal.payloads if (refusal.source_identity, kind) not in self.opaque]
            if not fresh:
                return None
            self.opaque.update((refusal.source_identity, kind) for kind in fresh)
            self.unsaved.setdefault(refusal.source_identity, []).extend(fresh)
            if refusal.tool == "web_search":
                return "same"
        rule = (refusal.source_id, refusal.tool, refusal.aspect) if refusal.tool is not None else None
        if self.resolves >= MAX_REFUSAL_RESOLVES or rule in self.rules:
            return "portable"
        self.resolves += 1
        if rule is not None:
            self.rules.add(rule)
        return "resolve"

    def render(self, selection: ModelSelection, *, portable: bool) -> ModelSelection:
        """``selection`` as the next request goes out: without the refused identities' opaque payloads, and portable
        when the refusal it answers asked for that."""
        endpoint = selection.endpoint
        if self.opaque:
            endpoint = replace(endpoint, opaque_refused=frozenset(self.opaque))
        if endpoint.source_identity in self.search_history:
            endpoint = search_history_endpoint(endpoint)
        if portable:
            endpoint = portable_endpoint(endpoint)
        return selection if endpoint is selection.endpoint else replace(selection, endpoint=endpoint)


def _same_hop(fresh: ModelEndpoint, refused: ModelEndpoint) -> bool:
    """A fresh hop that would send the refused request again: the same Source, account and model, with the same
    hosted-tool facts (§3.5)."""
    return (fresh.source_id, fresh.source_identity, fresh.model_id, fresh.hosted_tools) == (
        refused.source_id,
        refused.source_identity,
        refused.model_id,
        refused.hosted_tools,
    )


def _hop(endpoint: ModelEndpoint) -> tuple[Optional[str], str]:
    return endpoint.source_identity, endpoint.model_id


def _lower_effort(request: ModelRequest, selected: ModelSelection) -> str | None:
    """One supported step down, skipping aliases with identical wire behavior. Never turn thinking off."""
    levels = ("minimal", "low", "medium", "high", "xhigh", "max")
    effort = request.reasoning_effort
    if effort not in levels:
        return None
    endpoint = request.endpoint
    original = sent_effort(endpoint.protocol, endpoint.model_id, effort, google_subscription=endpoint.google_subscription)
    for level in reversed(levels[:levels.index(effort)]):
        if level in selected.capabilities.reasoning_efforts:
            wire = sent_effort(endpoint.protocol, endpoint.model_id, level, google_subscription=endpoint.google_subscription)
            if wire and wire != original:
                return level
    return None


@dataclass
class _Ladder:
    """One model request's progress through C-9 sections 3 and 8."""

    compacted: bool = False
    summary_failed: bool = False
    rolls: int = 0
    #: Whether the checkpoint that skips the older part was tried. It is the last before a drop, once per request.
    trimmed: bool = False
    #: Our count of a roll the provider refused as too long: the trimmed checkpoint reads at most half its history.
    refused_roll: int | None = None
    batch_halvings: int = 0
    #: The provider refused the request as overflow: the next stage takes a ladder step whatever it measures.
    refused: bool = False
    # Provisional projections belong to this one request. Never put a pretend row in the writer's transcript.
    drop: Mapping[str, Any] | None = None
    edits: dict[str, Mapping[str, Any]] = field(default_factory=dict)

    def project(self, rows: Sequence[ContextEntry], sid: str) -> tuple[ContextEntry, ...]:
        entries = list(rows)
        for kind, payload in self.pending():
            seq = entries[-1].context_seq + 1
            entries.append(ContextEntry(sid, seq, kind, f"uncommitted-{seq}", payload=payload))
        return tuple(entries)

    def pending(self) -> list[tuple[str, Mapping[str, Any]]]:
        rows = [("compaction", self.drop)] if self.drop is not None else []
        return [*rows, *(("context_edit", edit) for edit in self.edits.values())]


@dataclass
class _Attempt:
    """One model attempt of the run: the C-9 attempt ledger's entry (context.md section 10).

    ``message`` is the response, or the partial a failed attempt carried. ``committed``: it became a response
    row; ``audited``: its usage went to a ``ModelAttempt`` audit row (context.md section 10, invariant 4).
    """

    purpose: Literal["conversation", "side_turn"]
    message: Optional[AssistantMessage]
    # Only a conversation response needs the size of the request it answered, never its history.
    request_facts: Optional[dict[str, int | str]] = None
    error: Optional[ProviderError] = None
    committed: bool = False
    confirmed_refusal: bool = False
    audited: bool = False
    cache: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class _PreparedConversation:
    request: ModelRequest
    tools: dict[str, Tool]
    view: ContextView
    rows: tuple[ContextEntry, ...]
    accounting_messages: tuple[Message, ...]
    budget: Budget | None
    measured_tokens: int | None
    image_sizes: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class _Outcome:
    ok: bool
    overflow: bool = False


class _ResumeUnavailable(Exception):
    """No model call or publication happened. Take the normal path once, without saved work."""


class _SideTurnTooLarge(Exception):
    """A side turn's request that cannot fit the window; it is never sent."""


class Agent:
    """One Session's single writer. All methods run on the same asyncio loop.

    ``turn_id`` is the Avibe Turn id. ``steer``/``follow_up`` return False after
    finality closes admission, allowing the adapter to retain the input in P3.
    Tools that launch jobs must use ``agent.jobs`` (or pass one TrackingJobHost
    both here and to the tools) so abort owns every foreground handle.
    """

    def __init__(
        self,
        *,
        session_id: str,
        models: ModelRouter,
        tools: Sequence[Tool],
        hooks: Sequence[Hooks],
        store: TranscriptStore,
        jobs: JobHost,
        cwd: str,
        env: Optional[Mapping[str, str]] = None,
        system: str = "",
        max_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        reasoning_effort: Optional[str] = None,
        retry: RetryPolicy = RetryPolicy(),
        rehydrate: Optional[Callable[[Mapping[str, Any]], Sequence[Message]]] = None,
        context: Optional[ContextConfig] = None,
        discard_blank_final: Optional[Callable[[], Awaitable[bool]]] = None,
        steer_ready: Optional[Callable[[str], Awaitable[bool]]] = None,
        closing: Optional[Callable[[AssistantMessage], Awaitable[Optional[AgentInput]]]] = None,
        speaks_by_send: bool = False,
        speaks_in_apps: bool = False,
    ) -> None:
        self.session_id = session_id
        self.models = models
        self.store = store
        self.jobs = jobs if isinstance(jobs, TrackingJobHost) else TrackingJobHost(jobs)
        self.hooks = tuple(hooks)
        self.cwd, self.env = cwd, dict(env or {})
        self.defer_command_path = False
        self.system = system
        if max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        self.max_tokens, self.reasoning_effort = max_tokens, reasoning_effort
        self.retry = retry
        self._discard_blank_final = discard_blank_final
        self._steer_ready = steer_ready
        # Asked once a response would end the run: an input here goes on with it, as a follow-up would.
        # ``closed``: it is the last that came in. The host's work was done by then, so a request is asked once.
        # Behind an answer broken off for safety it was not done: that input is work like any other.
        self._closing = closing
        self.closed = False
        self._speaks_by_send = speaks_by_send
        self._speaks_in_apps = speaks_in_apps
        self.rehydrate = rehydrate
        if context is not None and self.hooks:
            # Hooks with context management are a post-v1 design item (plan section 10).
            raise ValueError("ContextConfig and user hooks are mutually exclusive in v1")
        self.context = context
        self._tools: dict[str, Tool] = {}
        self._run_tools: Optional[dict[str, Tool]] = None
        self.set_tools(tools)
        self._lock = asyncio.Lock()
        self._steers: deque[AgentInput] = deque()
        self._follow_ups: deque[AgentInput] = deque()
        self._running = False
        self._open = False
        self._consumer_closed = False
        self._ctx = RunContext(session_id, "", CancelToken())
        self._scope = RunScope(self._ctx.cancel)
        self._outcome = OutcomeOwner()
        self._rows: list[ContextEntry] = []
        #: The last row of the last request the model began to answer. Later inputs it has not read.
        self.read_through: int | None = None
        self._check_for_work = False
        self._condense = False
        self._checkpoint_lengths: Mapping[str, Any] | None = None
        self._carry_projection = ""
        self._committed_state: dict[str, Any] = {}
        self._committed_state_json = "{}"
        # C-9's per-run bound (section 10): unproductive checkpoint attempts this run, in memory only.
        self._unproductive = 0
        # The ``context_seq`` of each input this run consumed, its first and every steer: a checkpoint inside the Turn
        # keeps them as they were (C-9 section 5).
        self._turn_inputs: set[int] = set()
        self._legacy_omissions: tuple[str, ...] = ()
        self._pending_notice: tuple[str, RefusalNotice] | None = None
        # What a person typed, by input row id, as the host answered (None: not a person's message); a message never
        # changes, so the answer holds for the Agent's life (C-9 section 7, the memo).
        self._typed: dict[str, Optional[str]] = {}
        self._typed_failure: Optional[Exception] = None
        # The hops that rejected a request with an effort nobody states for their model.
        self._refuses_effort: set[tuple[Optional[str], str]] = set()
        # The run's attempt ledger (C-9): every model attempt, in order.
        self._attempts: list[_Attempt] = []
        # Only until the normal transcript/audit owner records this attempt. A Stop may close
        # an unfinished continuation or fork after an earlier physical POST already completed.
        self._unsettled_wire_facts: dict[int, dict[str, Any]] = {}
        self._refusals = _Refusals()
        # The C-9 cache clock deliberately keys the served provider/model boundary;
        # canonical rows also retain Source identity, but it is not a separate clock.
        self._last_model_at: dict[tuple[str, str], float] = {}
        self.cache_causes: tuple[Mapping[str, Any], ...] = ()
        self.prompt_pending = False
        self.prompt_notice = False
        self._cache_tracker = CacheTracker()
        self._cache_fork = False
        self._seq = 0
    @property
    def tools(self) -> tuple[Tool, ...]:
        """The configured tools, before a run takes its own fixed set."""
        return tuple(self._tools.values())

    def set_tools(self, tools: Sequence[Tool]) -> None:
        names = [tool.spec.name for tool in tools]
        if len(names) != len(set(names)):
            raise ValueError("tool names must be unique")
        self._tools = dict(zip(names, tools))
        if self._run_tools is not None:
            self._run_tools = dict(self._tools)

    async def steer(self, input: AgentInput, *, admit: Callable[[], Awaitable[bool]] | None = None, person: bool = False) -> bool:
        async with self._lock:
            if not self._open or self._ctx.cancel.cancelled:
                return False
            # Reserve this slot before committing external admission. Neither
            # draining nor closing can take the queue until we append.
            queued = deepcopy(input)
            if admit is not None and not await admit():
                return False
            self._steers.append(replace(queued, person_at=time.monotonic()) if person else queued)
            self.closed = False  # New work, from its admission on.
            return True

    async def follow_up(self, input: AgentInput) -> bool:
        async with self._lock:
            if not self._open or self._ctx.cancel.cancelled:
                return False
            self._follow_ups.append(deepcopy(input))
            self.closed = False
            return True

    async def take_pending_inputs(self) -> tuple[AgentInput, ...]:
        """Return accepted but unconsumed inputs to the adapter.

        Call after the run closes admission (normally after RunEnded). The
        adapter still has the original durable rows; this transfers admission
        ownership back in steer/follow-up priority order, exactly once. The
        inputs still belong to the Turn that accepted them, never to a new P3
        Turn (``recovery.md`` T3).
        """
        async with self._lock:
            if self._open:
                raise RuntimeError("cannot return pending inputs while admission is open")
            pending = tuple(deepcopy([*self._steers, *self._follow_ups]))
            self._steers.clear()
            self._follow_ups.clear()
            return pending

    def condense(self) -> bool:
        """The model itself asks for a checkpoint: before its next request in this run, as at the threshold.
        False while there is too little behind it for a checkpoint to make anything smaller."""
        used = next((a.message.usage for a in reversed(self._attempts) if a.purpose == "conversation" and a.message and a.message.usage), None)
        if not self._running or used is None:
            return False
        if used.input_tokens + used.cache_read_tokens + used.cache_write_tokens < CONDENSE_FLOOR:
            return False
        self._condense = True
        return True

    def abort(self, reason: str = "aborted") -> None:
        if self._running:
            self._outcome.primary("aborted")
            self._ctx.cancel.cancel(reason)

    @property
    def last_attempt_response(self) -> Optional[AssistantMessage]:
        """The latest conversation attempt's committed response, not an earlier attempt's.

        An output-free failure returns None, even when an earlier attempt in this
        run committed a partial. Adapters use this fact to qualify continuation.
        """
        attempt = next((item for item in reversed(self._attempts) if item.purpose == "conversation"), None)
        return deepcopy(attempt.message) if attempt is not None and attempt.committed else None

    def snapshot(self) -> Snapshot:
        """A committed cut, including only state that can be restored there."""
        seq = self._rows[-1].context_seq if self._rows else 0
        return Snapshot(self.session_id, seq, deepcopy(self._committed_state))

    async def dry_tick(
        self,
        *,
        selected: ModelSelection,
        entries: Sequence[ContextEntry] | None = None,
        context_seq: int | None = None,
        turn_inputs: Iterable[int] = (),
        gateway: bool = False,
        media_loader: MediaLoader | None = None,
    ) -> RequestPreview:
        """Reconstruct the next request at a committed cut, without running it.

        ``selected`` is explicit: resolving a router can activate a gateway or
        mutate its retry state. The host supplies a read-only route description.
        The current Agent configuration is used, not an invented historical
        system/tools/route snapshot. Hooks and pending client tools block a dry
        tick because their effects cannot safely be predicted. No hook, context
        transition, transcript write, model send or tool execution occurs here.
        """
        if context_seq is not None and (type(context_seq) is not int or context_seq < 0):
            raise ValueError("context_seq must be a nonnegative integer")
        async with self._lock:
            if self._running:
                raise RuntimeError("cannot preview an Agent with an active run")
            clocks = {}
            lengths = None
            stored_cut = entries is None and context_seq is not None
            if entries is None:
                runtime = (await self.store.load_for_preview(self.session_id) if context_seq is None else
                           await self.store.load_for_preview(self.session_id, context_seq=context_seq))
                entries = runtime.entries
                clocks = dict(runtime.response_clocks)
                epoch = runtime.carry_projection
                lengths = runtime.checkpoint_lengths if context_seq is None else None
                preview_session = self.session_id if context_seq is None else None
            else:
                epoch = ""
                preview_session = None
            rows = deepcopy(list(entries))
            head = max((row.context_seq for row in rows), default=0)
            if not stored_cut and context_seq is not None and context_seq > head:
                raise ValueError("context_seq is beyond the committed context")
            if context_seq is not None:
                rows = [row for row in rows if row.context_seq <= context_seq]
            projection = _borrowed_context_view(rows)
            snapshot = Snapshot(
                self.session_id, context_seq if stored_cut else max((row.context_seq for row in rows), default=0), deepcopy(dict(projection.state))
            )
            if self.hooks or self.rehydrate is not None:
                return RequestPreview(snapshot, "unsupported_hooks")
            if open_tool_calls(rows):
                return RequestPreview(snapshot, "pending_tools")
            # Only detached preparation state changes. Dependencies are shared
            # read-only; none of the run, commit or execution methods is entered.
            preparing = copy(self)
            preparing._rows = rows
            preparing._ctx = RunContext(self.session_id, "", CancelToken(), deepcopy(dict(projection.state)))
            preparing._scope = RunScope(preparing._ctx.cancel)
            preparing._run_tools = None
            preparing._turn_inputs = {seq for seq in turn_inputs if 0 < seq <= snapshot.context_seq}
            preparing._unproductive = 0
            preparing._carry_projection = epoch
            preparing._checkpoint_lengths = lengths
            preparing._last_model_at = clocks
            preparing._refusals = _Refusals.restored(projection.opaque_refused)
            if preparing.context is not None:
                now = preparing.context.clock()
                preparing.context = replace(preparing.context, clock=lambda: now)
            route = preparing._refusals.render(deepcopy(selected), portable=False)
            prepared = await preparing._prepare_conversation(preparing.system, route)
            transition = (
                preparing._context_transition(
                    prepared.request, prepared.view, prepared.budget, _Ladder(), image_sizes=prepared.image_sizes,
                )
                if prepared.budget is not None else None
            )
            facts = dict(
                request=prepared.request, capabilities=route.capabilities, budget=prepared.budget,
                turn_inputs=tuple(sorted(preparing._turn_inputs)),
            )
            if transition is not None:
                return RequestPreview(snapshot, "needs_context_transition", transition=transition, **facts)
        wire = await preview_wire_request(
            replace(prepared.request, thread_observation=ThreadObservation(preview_session, carry_projection=epoch)),
            gateway=gateway, media_loader=media_loader, session_id=preview_session,
        )
        if isinstance(wire, ProviderError):
            return RequestPreview(snapshot, "preparation_error", error=wire, **facts)
        return RequestPreview(snapshot, "ready", wire=wire, **facts)

    def run(self, input: AgentInput, *, turn_id: str, turn_inputs: Iterable[int] = ()) -> AsyncIterator[AgentEvent]:
        input = deepcopy(input)
        pins = set(turn_inputs)
        return self._pump(turn_id, lambda emit: self._drive(emit, input, consume=True, pins=pins))

    def resume(
        self,
        input: AgentInput,
        *,
        turn_id: str,
        turn_inputs: Iterable[int] | None = None,
        pending_inputs: Iterable[AgentInput] = (),
    ) -> AsyncIterator[AgentEvent]:
        """Continue from the committed transcript without consuming another input row.

        The input is still passed to ``before_run`` so existing hook setup remains
        unchanged; it is a control value, not a second transcript message. A fresh
        Agent can provide the source Turn's input sequence numbers so compaction
        pins only that Turn's inputs. Within the same Turn, newly admitted inputs
        extend the existing pins rather than replacing them. ``pending_inputs`` restores
        accepted but unconsumed steers behind the next response, not into its request.
        """
        input = deepcopy(input)
        resume_turn_inputs = None if turn_inputs is None else set(turn_inputs)
        return self._pump(
            turn_id,
            lambda emit: self._drive(emit, input, consume=False),
            preserve_turn_inputs=True,
            resume_turn_inputs=resume_turn_inputs,
            pending_inputs=deepcopy(tuple(pending_inputs)),
        )

    async def _pump(
        self,
        turn_id: str,
        drive: Callable[[Callable[..., Awaitable[None]]], Awaitable[None]],
        *,
        preserve_turn_inputs: bool = False,
        resume_turn_inputs: set[int] | None = None,
        pending_inputs: tuple[AgentInput, ...] = (),
    ) -> AsyncIterator[AgentEvent]:
        previous_turn_inputs = set(self._turn_inputs)
        previous_seq = self._seq
        async with self._lock:
            if self._running:
                raise RuntimeError("this Agent already has an active run")
            if self._steers or self._follow_ups:
                raise RuntimeError("return unconsumed inputs with take_pending_inputs() before starting another run")
            self._steers.extend(pending_inputs)
            continuing_turn = preserve_turn_inputs and self._ctx.turn_id == turn_id
            self._running = True
            self._open = True
            self._consumer_closed = False
            self._ctx = RunContext(self.session_id, turn_id, CancelToken())
            self._scope = RunScope(self._ctx.cancel)
            self._outcome = OutcomeOwner()
            self._pending_notice = None
            self._seq = previous_seq if continuing_turn else 0
            if preserve_turn_inputs:
                self._turn_inputs = (previous_turn_inputs if continuing_turn else set()) | set(resume_turn_inputs or ())

        # Bounded delivery applies backpressure to provider streaming. No emit
        # awaits this queue while holding the input-admission lock.
        events: asyncio.Queue[AgentEvent | None] = asyncio.Queue(maxsize=64)
        # Concurrent tool calls emit too, and a put can overtake one that waits for room in the full queue: events
        # enter it one at a time, in ``seq`` order.
        ordered = asyncio.Lock()

        async def emit(event_type: Any, **fields: Any) -> Optional[AgentEvent]:
            async with ordered:
                if self._consumer_closed:
                    return None
                event = event_type(turn_id=turn_id, seq=self._seq, **fields)
                self._seq += 1
                await events.put(event)
                return event

        def wake_consumer(_: asyncio.Task) -> None:
            # Only an empty queue can have a sleeping consumer. Otherwise
            # draining it will expose worker.done(), even when all 64 slots are full.
            if events.empty():
                events.put_nowait(None)

        worker = asyncio.create_task(drive(emit))
        worker.add_done_callback(wake_consumer)
        try:
            while True:
                try:
                    event = events.get_nowait()
                except asyncio.QueueEmpty:
                    if worker.done():
                        break
                    event = await events.get()
                if event is None:
                    break
                yield event
            await worker
        finally:
            if not worker.done():
                self._consumer_closed = True
                self.abort("event consumer closed")
                worker.cancel()
            try:
                with suppress(asyncio.CancelledError):
                    await worker
            finally:
                async with self._lock:
                    self._running = self._open = False
                    self._run_tools = None

    async def _save_refusals(self) -> None:
        """Keep the run's new opaque refusals in the Session, so its later turns never send what was refused."""
        unsaved, self._refusals.unsaved = self._refusals.unsaved, {}
        for identity, payloads in unsaved.items():
            entry = {"version": 1, "source_identity": identity, "payloads": payloads}
            row = await self._scope.call(
                lambda entry=entry: self.store.append_payload(self.session_id, "replay_refusal", entry),
                interruptible=False,
            )
            self._rows.append(row)

    async def _save_state(self, *, cleanup: bool = False) -> None:
        """Hook state at a commit point; a C-9 transition writes it with its own rows (``_commit_context``)."""
        representation = state_representation(self._ctx.state)
        if representation == self._committed_state_json:
            return
        state = deepcopy(self._ctx.state)

        async def persist() -> ContextEntry:
            return await self.store.append_payload(self.session_id, "agent_state", {"version": 1, "state": state})

        row = await persist() if cleanup else await self._scope.call(persist, interruptible=False)
        self._rows.append(row)
        self._committed_state = deepcopy(state)
        self._committed_state_json = representation

    async def _hook(self, factory: Callable[[], Awaitable[T]], *, cleanup: bool = False) -> T:
        result = await factory() if cleanup else await self._scope.call(factory)
        state_representation(self._ctx.state)
        # End is a directive; its owning stage selects the outcome only after
        # the required state and step commits have succeeded.
        return result

    async def _consume(self, input: AgentInput) -> None:
        validate_message_append(self._rows, session_id=self.session_id, kind="input", message=input.message)
        await self._save_state()
        row = await self._scope.call(
            lambda: self.store.consume_input(self.session_id, input.message_id, deepcopy(input.message)),
            interruptible=False,
        )
        self._rows.append(row)
        self._turn_inputs.add(row.context_seq)

    def _inputs_unanswered(self, cut: Mapping[str, Any] | None = None) -> tuple[str, ...]:
        """The input rows of this Session behind its last response, oldest first, as far as the sent view holds them."""
        ids = []
        for row in reversed(self._rows):
            if row.kind == "response" or row.session_id != self.session_id:
                break
            if row.kind == "compaction" and cut is None:
                cut = row.payload
            elif row.kind == "input" and (
                cut is None or row.context_seq >= cut["first_kept_seq"] or row.context_seq in cut["kept_inputs"]
            ):
                ids.append(row.row_id)
        return tuple(reversed(ids))

    def _validate_response(self, message: AssistantMessage, *, after: Sequence[Message] = ()) -> None:
        """A response is valid after the committed rows and then ``after`` (a side turn's own messages)."""
        entries = list(self._rows)
        seq = max((entry.context_seq for entry in entries), default=0)
        for item in after:
            seq += 1
            kind: EntryKind = (
                "input"
                if isinstance(item, UserMessage)
                else "response"
                if isinstance(item, AssistantMessage)
                else "tool_result"
            )
            entries.append(ContextEntry(self.session_id, seq, kind, f"uncommitted-{seq}", item))
        try:
            validate_message_append(entries, session_id=self.session_id, kind="response", message=message)
        except ProjectionError as error:
            raise ProviderProtocolViolation(f"Provider protocol violation: {error}") from error

    async def _response(
        self, message: AssistantMessage, *, final: bool, replied: Optional[bool] = None, superseded: bool = False
    ) -> ContextEntry:
        self._validate_response(message)
        await self._save_state()
        # The attempt this response answered: the ledger's latest conversation attempt (the C-9 anchor).
        attempt = next((item for item in reversed(self._attempts) if item.purpose == "conversation"), None)
        facts = {"request": attempt.request_facts, "cache": attempt.cache} if attempt and attempt.request_facts is not None else {}
        if self._legacy_omissions:
            # The first successor must remember how an old, stuck prefix was actually sent.
            message = replace(message, refusal_omitted=(*self._legacy_omissions, *(message.refusal_omitted or ())))
        row = await self._scope.call(
            lambda: self.store.append_response(
                self.session_id,
                deepcopy(message),
                final=final,
                replied=replied,
                superseded=superseded,
                **facts,
            ),
            interruptible=False,
        )
        self._legacy_omissions = ()
        if message.refusal_notice is not None:
            self._pending_notice = None  # MessageCommitted now owns delivery.
        if attempt is not None:
            attempt.committed = True
            self._unsettled_wire_facts.pop(id(attempt.cache), None)
        self._rows.append(row)
        return row

    async def _drive(
        self,
        emit: Callable[..., Awaitable[None]],
        input: AgentInput,
        *,
        consume: bool,
        pins: set[int] | None = None,
    ) -> None:
        """One run of ``input`` or one transcript-only continuation."""
        loaded = False
        try:
            try:
                await emit(RunStarted)
                # Preflight before hooks or input consumption. Reuse the selection
                # for the first request; later attempts resolve the route afresh.
                selected = await self._scope.call(self.models.resolve)
                self._check_model_route(selected)
                runtime = await self._scope.call(lambda: self.store.load_for_run(self.session_id))
                self._rows = list(runtime.entries)
                if any(row.kind == "context_return" for row in self._rows):
                    # Immutable provenance wins even on a reused Agent. Do not ask
                    # the host for the mutable source of a restored input again.
                    self._typed = {row.row_id: row.payload["saved_input"]["typed"] for row in self._rows
                                   if row.kind == "input" and "saved_input" in row.payload}
                    self._typed_failure = None
                    self._last_model_at.clear()
                self._carry_projection = runtime.carry_projection
                self._checkpoint_lengths = runtime.checkpoint_lengths
                self._check_for_work = bool(self.context and self.context.checkpoint_store)
                self._condense = False
                for route, used_at in runtime.response_clocks.items():
                    self._last_model_at[route] = max(self._last_model_at.get(route, used_at), used_at)
                if self.context is not None:
                    attempts = await self._scope.call(lambda: self.store.load_cache_attempts(self.session_id))
                    self._cache_tracker = CacheTracker()
                    self._cache_tracker.restore((), (*runtime.cache_records, *attempts))
                    del attempts
                    self._cache_tracker.change_seqs = dict(runtime.change_seqs)
                    self._cache_fork = bool(self._rows) and not any(row.session_id == self.session_id for row in self._rows)
                projection = _borrowed_context_view(self._rows)
                self._legacy_omissions = refusal_memory.history(self._rows).legacy if projection.omitted else ()
                self._ctx.state = deepcopy(dict(projection.state))
                self._committed_state_json = state_representation(self._ctx.state)
                self._committed_state = deepcopy(self._ctx.state)
                self._unproductive = 0
                if consume:
                    self._turn_inputs = pins or set()
                self._attempts = []
                # The Session's earlier opaque refusals hold from this run's first request.
                self._refusals = _Refusals.restored(projection.opaque_refused)
                # The run owns the rows now. Don't keep the startup units through every model wait.
                del projection, runtime
                loaded = True
                system = self.system
                self._run_tools = dict(self._tools)
                for hook in self.hooks:
                    setup = await self._hook(lambda: hook.before_run(deepcopy(input), self._ctx))
                    if setup is not None:
                        if setup.system is not None:
                            system = setup.system
                        if setup.tools is not None:
                            names = [tool.spec.name for tool in setup.tools]
                            if len(names) != len(set(names)):
                                raise ValueError("tool names must be unique")
                            self._run_tools = dict(zip(names, setup.tools))
                if consume:
                    await self._consume(input)
                # A resumed transcript keeps its queue behind the next response (``resume``).
                self._outcome.primary(
                    await self._loop(system, emit, selected, transcript_resume=not consume)
                )
            except _Ended:
                self._outcome.primary("ended_by_hook")
            except _Exhausted as error:
                decided = self._outcome.primary("context_exhausted")
                await emit(ContextExhausted, limit=error.limit, parts=error.parts)
                await self._error(emit, error.kind, str(error), "local", cause=decided)
            except _Aborted:
                self._outcome.primary("aborted")
            except asyncio.CancelledError:
                decided = self._outcome.primary("aborted")
                self._ctx.cancel.cancel("event consumer closed" if self._consumer_closed else "dependency cancelled")
                if not self._consumer_closed:
                    message = "An agent dependency was cancelled."
                    await self._error(emit, "dependency_cancelled", message, "local", cause=decided)
            except Exception as error:
                decided = self._outcome.primary("error")
                if isinstance(error, HookStateError):
                    self._ctx.state = deepcopy(self._committed_state)
                # A response the transcript cannot hold is the served model's; any other exception is the loop's own.
                origin = "source" if isinstance(error, ProviderProtocolViolation) else "local"
                await self._error(emit, type(error).__name__, str(error), origin, cause=decided)
        finally:
            # If an external cancellation interrupted an exception handler,
            # admission still records its first cause before cleanup starts.
            self._outcome.primary("aborted" if self._ctx.cancel.cancelled else "error")
            self._scope.stop()
            # Cleanup is a separate joined task, outside cancelled admission.
            # Consumer closure cannot interrupt commit/job ownership release.
            cleanup = asyncio.create_task(self._finish(loaded, emit, run_hooks=input is not None))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
        if self._consumer_closed:
            raise asyncio.CancelledError()
        await emit(RunEnded, reason=self._outcome.reason, cause=self._outcome.cause,
                   overflow_relieved=self._outcome.overflow_relieved,
                   refusal_notice=None if self._outcome.reason == "aborted" else self._pending_notice)

    async def _error(
        self,
        emit: Callable[..., Awaitable[Any]],
        kind: str,
        message: str,
        origin: ErrorOrigin,
        *,
        cause: bool,
        provider_error: Optional[ProviderError] = None,
        continuable: bool = False,
    ) -> None:
        """The one place the loop announces an error: ``origin`` as its caller states it, where the error is raised.

        ``cause``: the error decided the run's outcome (``OutcomeOwner.primary``), so ``RunEnded`` names it; a
        diagnostic never does.
        """
        event = await emit(
            AgentError, kind=kind, message=message, origin=origin,
            retryable=provider_error.retryable if provider_error is not None else False,
            continuable=provider_error.continuable if provider_error is not None else continuable,
            retry_after_s=provider_error.retry_after_s if provider_error is not None else None,
            pending_input_retry=provider_error.pending_input_retry if provider_error is not None else False,
        )
        if cause:
            self._outcome.cause = event

    async def _flush_diagnostics(self, emit: Callable[..., Awaitable[None]]) -> None:
        while self._outcome.diagnostics:
            kind, message = self._outcome.diagnostics[0]
            await self._error(emit, kind, message, "local", cause=False)
            self._outcome.diagnostics.popleft()

    async def _cleanup(self, factory: Callable[[], Awaitable[Any]], *, stream: bool = False) -> None:
        try:
            await factory()
        except (Exception, asyncio.CancelledError) as error:
            if isinstance(error, HookStateError):
                self._ctx.state = deepcopy(self._committed_state)
            kind = (
                "stream_cleanup"
                if stream
                else ("dependency_cancelled" if isinstance(error, asyncio.CancelledError) else type(error).__name__)
            )
            self._outcome.diagnostic(kind, f"Cleanup failed: {type(error).__name__}: {error}")

    async def _finish(self, loaded: bool, emit: Callable[..., Awaitable[None]], *, run_hooks: bool) -> None:
        async with self._lock:
            self._open = False
        await self._scope.close()
        # No new run operation after Stop: the joined cleanup owns any completed POST that
        # never acquired a transcript row. Never keep the incomplete POST or copy usage here.
        dangling, self._unsettled_wire_facts = self._unsettled_wire_facts, {}
        for facts in dangling.values():
            if facts['successful_wires']:
                await self._cleanup(lambda facts=facts: self.store.append_audit(
                    self.session_id, 'attempt', {'version': 1, 'error': None, 'cache': {**facts, 'receipt_only': True},
                                                 'cache_state': list(self._cache_tracker.latest.values())},
                ))
        await self._flush_diagnostics(emit)
        try:
            if loaded:
                await self._cleanup(lambda: self._save_state(cleanup=True))
                if run_hooks:
                    outcome = RunOutcome(self._ctx.turn_id, self._outcome.reason, self.snapshot())
                    for hook in self.hooks:
                        await self._cleanup(
                            lambda: self._hook(lambda: hook.after_run(outcome, self._ctx), cleanup=True)
                        )
                    await self._cleanup(lambda: self._save_state(cleanup=True))
        finally:
            # Sweep on every terminal path, including failed tool cleanup and
            # cleanup hooks. Handed-over handles are no longer foreground.
            try:
                reason = "aborted" if self._outcome.reason == "aborted" or self._ctx.cancel.cancelled else "killed"
                await self.jobs.kill_foreground(self.session_id, reason=reason)
            except Exception as error:
                decided = self._outcome.foreground_leaked()
                if self._consumer_closed:
                    raise
                if decided:
                    # It decided the outcome, so it is the cause ``RunEnded`` names (C-3 section 6).
                    await self._error(emit, type(error).__name__, str(error), "local", cause=True)
                else:
                    self._outcome.diagnostic(type(error).__name__, str(error))
            await self._flush_diagnostics(emit)

    @staticmethod
    def _check_model_route(selected: ModelSelection) -> None:
        if selected.capabilities.supports_tools is False:
            raise UnsupportedModelRoute("The selected model does not support tools; the agent requires tool support.")

    def _rehydrated(self) -> tuple[Message, ...]:
        return tuple(self.rehydrate(deepcopy(self._ctx.state))) if self.rehydrate else ()

    async def _request(
        self,
        system: str,
        selected: ModelSelection,
        *,
        owned_messages: tuple[Message, ...],
    ) -> tuple[ModelRequest, dict[str, Tool]]:
        """Compose the conversation request, then apply the user's before_model hooks."""
        request, tools = self._built(system, selected, messages=owned_messages)
        for hook in self.hooks:
            decision = await self._hook(lambda: hook.before_model(request, self._ctx))
            if isinstance(decision, End):
                await self._save_state()
                raise _Ended()
            if decision is not None:
                request = decision
        allowed = {spec.name for spec in request.tools}
        return request, {name: tool for name, tool in tools.items() if name in allowed}

    def _built(
        self,
        system: str,
        selected: ModelSelection,
        *,
        messages: tuple[Message, ...],
        max_tokens: Optional[int] = None,
    ) -> tuple[ModelRequest, dict[str, Tool]]:
        """Build without copying history. Budget-only requests can borrow; hooks and providers need owned messages."""
        self._check_model_route(selected)
        capabilities = selected.capabilities
        effort = capabilities.effort_aliases.get(self.reasoning_effort or "", self.reasoning_effort)
        # Where nobody states the levels, the chosen one goes out until the Source refuses it (``_model``).
        takes = (
            effort in capabilities.reasoning_efforts
            if capabilities.reasoning_efforts
            else _hop(selected.endpoint) not in self._refuses_effort
        )
        tools = dict(self._run_tools if self._run_tools is not None else self._tools)
        request = ModelRequest(
            endpoint=clone_endpoint(selected.endpoint),
            system=system,
            messages=messages,
            tools=tuple(clone_tool_spec(tool.spec) for tool in tools.values()),
            max_tokens=output_tokens(capabilities, self.max_tokens) if max_tokens is None else max_tokens,
            reasoning_effort=(effort or None) if capabilities.supports_reasoning is not False and takes else None,
            supports_images=capabilities.supports_images is True,
            speaks_by_send=self._speaks_by_send,
        )
        return request, tools

    @asynccontextmanager
    async def _model(
        self,
        system: str,
        emit: Callable[..., Awaitable[None]],
        selected: Optional[ModelSelection] = None,
        *,
        compose: Optional[Callable[[ModelSelection], Awaitable[tuple[ModelRequest, dict[str, Tool], int | None]]]] = None,
        purpose: Literal["conversation", "side_turn"] = "conversation",
        checkpoint: message_threads.CheckpointThread | None = None,
        after: Sequence[Message] = (),
        steerable: bool = False,
        transcript_resume: bool = False,
        recovering: bool = False,
        checkpoint_results: bool = False,
    ) -> AsyncIterator[tuple[Done | ProviderError, dict[str, Tool]]]:
        """One model request with its transient retries.

        ``compose(selection)`` is the request pipeline: it returns the final request, which is sent unchanged.
        A conversation request's pipeline is ``_compose``, which admits queued steers when ``steerable``. Every
        attempt enters the run's attempt ledger. A conversation request the provider rejects as overflow goes back
        through the pipeline with the ladder told to shrink (C-9 section 8). A side turn's attempt is never context.

        Admission is here, for every purpose: the response the caller receives (or a partial with content) is
        valid after the committed rows and ``after``, the messages the request carried beyond them (a side turn's
        prompt and its own turn), or ``ProviderProtocolViolation`` is raised before anyone acts on it.
        """
        ladder = _Ladder()
        first = len(self._attempts)
        failure: Optional[BaseException] = None
        aborted = False
        try:
            retries = 0
            started = time.monotonic()
            retry_error: Optional[ProviderError] = None
            # A response that dropped after thinking alone is retried once per request (C-2 ``provider.md``): some
            # prompts drop at the same point every time.
            thinking_retried = False
            # A refusal is answered by a changed rendering (§3.5, ``_Refusals``): the hop a gateway hand-back refused,
            # and whether the next request goes portable. Search-history trials keep the same hop.
            refused: Optional[ModelEndpoint] = None
            portable = False
            # A provider that refuses a conversation request is asked once more, unchanged, when the refusal would
            # otherwise end the Turn with nothing shown: refusals are rarely deterministic, and the attempt is never
            # context (invariant 4). Only a silent refusal of that same input can authorize omission.
            refusal_retried = False
            refused_request: ModelRequest | None = None
            omitted: dict[tuple, set[str]] = {}
            switched: tuple[tuple, set[str]] | None = None
            batches: set[tuple[bool, bool]] = set()
            while True:
                self._scope.check()
                if retry_error is not None and time.monotonic() - started >= self.retry.max_elapsed_s:
                    yield retry_error, {}
                    return
                if selected is None:
                    selected = await self._scope.call(self.models.resolve)
                    portable = portable or (refused is not None and _same_hop(selected.endpoint, refused))
                # Resolution is the last async stage before request admission.
                # Expiry wins before route validation, projection, rehydration or
                # hooks can replace the original error or persist new side effects.
                if retry_error is not None and time.monotonic() - started >= self.retry.max_elapsed_s:
                    yield retry_error, {}
                    return
                route = selected
                rendered = self._refusals.render(selected, portable=portable)
                sent_plan = provisional = None
                if compose is None:
                    prepared = await self._compose(system, rendered, emit, ladder, steerable=steerable)
                    request, tools, measured_tokens = prepared.request, prepared.tools, prepared.measured_tokens
                    # Only a failed provisional publication needs the view immediately. For a terminal
                    # overflow keep the exact row references, not a second graph of units for the whole stream.
                    sent_plan, sent_rows = prepared.budget, prepared.rows
                    sent_request = (request if prepared.accounting_messages is request.messages else
                                    replace(request, messages=prepared.accounting_messages))
                    sent_through = prepared.view.context_seq
                    if ladder.drop is not None or ladder.edits:
                        provisional = prepared.view
                    del prepared
                else:
                    request, tools, measured_tokens = await compose(rendered)
                selected, refused, portable = None, None, False
                if retry_error is not None and time.monotonic() - started >= self.retry.max_elapsed_s:
                    yield retry_error, tools
                    return
                self._scope.check()
                cache = None
                if self.context is not None:
                    cache = await self._scope.call(lambda: asyncio.to_thread(
                        self._cache_tracker.begin, request, self._rows, now=self.context.clock(),
                        causes=self.cache_causes, fork=self._cache_fork,
                    ))
                    cache.update(prompt_pending=self.prompt_pending, prompt_notice=self.prompt_notice, successful_wires=[])
                    request = replace(request, successful_wires=cache['successful_wires'], stream_requests=[])
                    self._unsettled_wire_facts[id(cache)] = {
                        key: cache[key] for key in ('version', 'started_at', 'provider', 'model', 'protocol', 'successful_wires')
                    }
                if request.endpoint.protocol == "openai_responses" and purpose == "conversation":
                    observation = ThreadObservation(self.session_id, carry_projection=self._carry_projection,
                                                    ordinary_retry=len(self._attempts) > first)
                    request = replace(request, thread_observation=observation)
                    if cache is not None:
                        cache["responses_frames"] = observation.attempts
                if request.endpoint.protocol == "anthropic":
                    observation = ThreadObservation(
                        self.session_id if purpose == "conversation" else None,
                        checkpoint=checkpoint,
                        ordinary_retry=len(self._attempts) > first,
                        carry_projection=self._carry_projection,
                        transcript_resume=transcript_resume,
                    )
                    request = replace(request, thread_observation=observation)
                    if cache is not None:
                        cache["thread_attempts"] = observation.attempts
                    # A Stop during full replay must not erase the rejected thread send, even in a checkpoint.
                    if purpose == "conversation" or checkpoint is not None:

                        async def settle_discard(wire_attempt: dict) -> None:
                            # A rejected send is a non-context attempt, not part of the replacement's context size.
                            usage = wire_attempt.get("discarded_usage")
                            if cache is None and usage is None:
                                return
                            payload = {"version": 1, "error": wire_attempt["failure"]}
                            if usage is not None:
                                payload["usage"] = usage
                            if cache is not None:
                                facts = {k: v for k, v in cache.items() if k not in BASELINE_FIELDS and k != "thread_attempts"}
                                facts.update(
                                    successful_wires=[],
                                    thread_attempts=[wire_attempt],
                                    writes_by_ttl=wire_attempt.get("writes_by_ttl", {}),
                                    cache_write_basis=wire_attempt.get("cache_write_basis", "unknown"),
                                )
                                payload["cache"] = facts
                                payload["cache_state"] = list(self._cache_tracker.latest.values())
                            await self._audit("attempt", payload)

                        observation.settle_discard = settle_discard
                trial = None
                identity = request.endpoint.source_identity
                if request.supports_images:
                    ep = request.endpoint
                    source = (identity,) if identity else (ep.provider, ep.protocol, ep.source_id, ep.base_url)
                    body = None
                    if request_image_tokens(request.messages):
                        base = next((r.row_id for r in reversed(self._rows) if r.kind == "compaction"),
                                    self._rows[0].row_id if self._rows else "")
                        chat = self._refusals.bodies.setdefault(
                            ("conversation", source, base), BodyBudget(self.session_id, "conversation", base),
                        )
                        body = chat if purpose == "conversation" else self._refusals.bodies.setdefault(
                            (purpose, source, base), BodyBudget(self.session_id, purpose, base, chat=chat),
                        )
                        body.inputs = request_image_tokens(tuple(
                            row.message for row in self._rows if row.context_seq in self._turn_inputs and row.kind == "input"
                        ))
                    if body:
                        body.local = not self.closed and (True, self._refusals.ordinary_images) not in batches
                    trial = ImageTrial(
                        omitted.setdefault(source, set()), self._refusals.confirmed_images.setdefault(source, set()),
                        ordinary=self._refusals.ordinary_images, body=body,
                    )
                    request = replace(request, image_trial=trial)
                pending_inputs = self._inputs_unanswered(ladder.drop) if purpose == "conversation" else ()

                async def uploaded() -> None:
                    nonlocal pending_inputs
                    if pending_inputs:
                        ids, pending_inputs = pending_inputs, ()
                        await emit(InputsSent, message_ids=ids, at=datetime.now(timezone.utc).isoformat())

                if pending_inputs:
                    request = replace(request, on_upload=uploaded)
                stream = self.models.provider_for(request.endpoint.protocol).stream(request, self._ctx.cancel)
                # Only the provider needs the detached copy. Keep the same attempt's observations
                # and the exact projected messages for token facts, refusal comparison and relief.
                if compose is None and request.messages is not sent_request.messages:
                    request = replace(request, messages=sent_request.messages)
                streamed = False
                streamed_text = False
                terminal = None
                relieve = False
                model_stream_opened()
                try:
                    async with aclosing(self._scope.iter_stream(stream)) as events:
                        async for event in events:
                            # Every Done accepts the request, even a quiet tick or a silent refusal. Only a
                            # provider error without partial output leaves the trial unconfirmed.
                            if (ladder.drop is not None or ladder.edits) and (
                                not isinstance(event, ProviderError) or event.partial and event.partial.content
                            ):
                                self._scope.check()
                                try:
                                    await self._publish_relief(ladder, emit)
                                except (_Aborted, asyncio.CancelledError):
                                    raise
                                except Exception as exc:
                                    served = (event.message if isinstance(event, Done) else
                                              event.partial if isinstance(event, ProviderError) else None)
                                    self._attempts.append(_Attempt(purpose, served, cache=cache))
                                    self._outcome.diagnostic(type(exc).__name__, "Overflow relief write failed")
                                    assert provisional is not None and sent_plan is not None
                                    raise self._exhausted(sent_request, provisional, sent_plan, kind="overflow") from exc
                            if pending_inputs and not isinstance(event, ProviderError):
                                # Providers without a transport callback: output proves admission.
                                await uploaded()
                            if isinstance(event, (Done, ProviderError)):
                                terminal = event
                                break
                            streamed = True
                            if purpose == "conversation":
                                self.read_through = self._rows[-1].context_seq
                            if isinstance(event, TextDelta):
                                if event.delta and event.delta.strip():
                                    streamed_text = True
                                await emit(AssistantTextDelta, delta=event.delta)
                            elif isinstance(event, ThinkingDelta):
                                await emit(AssistantThinkingDelta, delta=event.delta)
                    if terminal is None:
                        terminal = ProviderError("unknown", "Provider stream ended without a terminal event.", False)
                    if isinstance(terminal, UnsupportedResume):
                        # No send, attempt, source failure, or cache clock update.
                        yield terminal, tools
                        return
                    # Local planning is not a paid refusal. The larger ordinary fit and an upstream
                    # with a smaller ceiling may each need relief even after a local cut.
                    batch = False
                    if (not self.closed and isinstance(terminal, ProviderError) and terminal.kind == "overflow"
                            and trial and trial.body
                            and (terminal.oversized_bytes or terminal.status == 413) and not terminal.silence_exhausted
                            and not streamed and (terminal.partial is None or not terminal.partial.content)):
                        stage = (bool(terminal.oversized_bytes), trial.ordinary)
                        batch = stage not in batches and trial.body.shrink(terminal.oversized_bytes)
                        if batch:
                            batches.add(stage)
                    if batch and terminal.oversized_bytes and not (
                        request.stream_requests or request.successful_wires
                        or (request.thread_observation and request.thread_observation.attempts)
                    ):
                        # Local planning sent nothing. Do not advance the cache clock or record a model attempt.
                        self._unsettled_wire_facts.pop(id(cache), None)
                        selected, switched = route, None
                        continue
                    if self.context is not None:
                        served = terminal.message if isinstance(terminal, Done) else terminal.partial
                        upstream = served.origin if served is not None else endpoint_origin(request.endpoint)
                        self._last_model_at[_cache_of(upstream)] = self.context.clock()
                        if request.stream_requests:
                            cache['stream_requests'] = request.stream_requests
                        self._cache_tracker.finish(cache, served, rows=self._rows)
                        if served is not None and served.usage is not None:
                            self.cache_causes, self._cache_fork = (), False
                    self._attempts.append(
                        _Attempt(
                            purpose,
                            terminal.message if isinstance(terminal, Done) else terminal.partial,
                            error=None if isinstance(terminal, Done) else terminal,
                            cache=cache,
                        )
                    )
                    relieve = (
                        purpose == "conversation"
                        and self.context is not None
                        and isinstance(terminal, ProviderError)
                        and terminal.kind == "overflow"
                        # Only an overflow before any output: once something was streamed, the user saw it.
                        and not streamed
                        and (terminal.partial is None or not terminal.partial.content)
                    )
                    search_recovery = (
                        isinstance(terminal, ProviderError)
                        and terminal.refusal is not None
                        and (
                            terminal.refusal.kind == "search_history"
                            or (terminal.refusal.kind == "opaque_refused" and terminal.refusal.tool == "web_search")
                        )
                    )
                    # A provider naming a sent part proves that rejection even on the final attempt.
                    if (trial and trial.named and isinstance(terminal, ProviderError) and terminal.refusal is not None
                            and terminal.refusal.kind == "image" and not streamed
                            and (terminal.partial is None or not terminal.partial.content)):
                        await trial.confirm(identity, trial.named)
                    rerender = (
                        self._refusals.answer(terminal.refusal, trial)
                        if isinstance(terminal, ProviderError)
                        and terminal.refusal is not None
                        and (terminal.refusal.kind != "image" or trial is not None)
                        and (
                            search_recovery
                            or (not streamed and (terminal.partial is None or not terminal.partial.content))
                        )
                        else None
                    )
                    # The level may be what the Source rejects, and nobody said it takes one: the request goes out once
                    # more without it. A level can raise max_tokens past a small window, but dropping it cannot
                    # repair a prompt the provider explicitly says is already too long on its own.
                    drop_effort = (
                        isinstance(terminal, ProviderError)
                        and terminal.kind in {"invalid_request", "overflow"}
                        and not terminal.oversized_bytes and terminal.status != 413
                        and not is_input_overflow(terminal)
                        and rerender is None
                        and not streamed
                        and (terminal.partial is None or not terminal.partial.content)
                        and request.reasoning_effort is not None
                        and not route.capabilities.reasoning_efforts
                        and _hop(route.endpoint) not in self._refuses_effort
                    )
                    relieve = relieve and not drop_effort
                    # Only a refusal that would end the Turn as a failure: no text shown and no pending input that
                    # keeps the Turn going past it. Thinking deltas are private (Vibey displays committed rows), and
                    # tool calls are never run before admission, so nothing of this request has reached the user.
                    refusal_retry = (
                        (purpose == "conversation" or checkpoint_results)
                        and not refusal_retried
                        and not recovering
                        and isinstance(terminal, Done)
                        and terminal.message.stop_reason == "refusal"
                        and not streamed_text
                        and not has_reply(terminal.message)
                        and not self._steers
                        and not self._follow_ups
                    )
                    # Search-history repair owns one changed-request trial even after deltas. No client tool from
                    # this attempt has run: _loop executes only a committed, successful tool-use response. Failed
                    # deltas stay speculative (Vibey displays committed rows); audit usage rather than publishing a
                    # failed narration and consuming a separate transcript-continuation budget.
                    delay = (
                        self.retry.delay(terminal, retries=retries, streamed=streamed, elapsed_s=time.monotonic() - started)
                        if isinstance(terminal, ProviderError) and not relieve and rerender is None and not drop_effort
                        else None
                    )
                    if recovering:
                        batch = False
                    if self.closed or recovering:
                        relieve = drop_effort = refusal_retry = False
                        rerender = delay = None
                    if delay is not None and terminal.after_thinking:
                        if thinking_retried:
                            delay = None
                        thinking_retried = True
                    if delay is None and not batch and not relieve and rerender is None and not refusal_retry and not drop_effort:
                        if refusal_retried:
                            outcome = (
                                "failed"
                                if not isinstance(terminal, Done)
                                else "refused again"
                                if terminal.message.stop_reason == "refusal"
                                else "answered"
                            )
                            logger.info("Model refusal retry %s: session=%s", outcome, self.session_id)
                        # Admitted here; the caller commits it inside the scope,
                        # BEFORE aclose. Never retry an accepted terminal.
                        admitted = terminal.message if isinstance(terminal, Done) else terminal.partial
                        if isinstance(terminal, Done) or (admitted is not None and admitted.content):
                            self._validate_response(admitted, after=after)
                            if purpose == "conversation" and self.context is not None:
                                self._attempts[-1].request_facts = request_facts(request, measured_tokens=measured_tokens)
                                if self._carry_projection:
                                    self._attempts[-1].request_facts["carry_projection"] = self._carry_projection
                        if (trial and isinstance(terminal, Done)
                                and terminal.message.stop_reason in ("stop", "tool_use", "length")
                                and (has_reply(terminal.message) or terminal.message.tool_calls)):
                            if trial.body:
                                await trial.body.accepted()
                            if trial.skipped:
                                await trial.confirm(identity, trial.skipped)
                            elif switched and switched[0] == source:
                                # Only an immediate success with the originals still present implicates the copies.
                                if switched[1].issubset(set().union(*trial.sent.values())):
                                    await trial.confirm(identity, {f"copy:{key}" for key in switched[1]})
                        if ((purpose == "conversation" or checkpoint_results) and isinstance(terminal, Done)
                                and refusal_memory.silent_refusal(terminal.message)):
                            # Even a single refusal can be committed when a delivery was waiting.
                            # Mark it explicitly, so reload cannot mistake it for an old final refusal.
                            terminal = replace(terminal, message=replace(terminal.message, refusal_omitted=()))
                            self._attempts[-1].confirmed_refusal = not streamed_text and (
                                recovering or (refused_request is not None and refused_request == request)
                            )
                        yield terminal, tools
                        # The caller has committed any partial and fixed the primary cause. A streamed answer or a
                        # one-shot request cannot be replayed. Cut the *sent* view, never the new partial as a unit.
                        if (sent_plan is not None and isinstance(terminal, ProviderError) and terminal.kind == "overflow"
                                and self._outcome.cause is not None and self._outcome.cause.kind == "overflow"
                                and not self._unanswered_cut(sent_through)):
                            view = provisional or await read_in_worker(_borrowed_context_view, sent_rows)
                            await self._prefetch_typed(view)
                            self._outcome.overflow_relieved = await self._reduce_context(
                                system, rendered, sent_request, view, sent_plan, emit,
                                refused=ladder, terminal=True,
                            )
                        return
                finally:
                    try:
                        close = getattr(stream, "aclose", None)
                        if close is not None:
                            await self._cleanup(close, stream=True)
                    finally:
                        model_stream_closed()
                # The attempt is not the run's answer and is never context (invariant 4): it stays in the ledger and
                # the audit. A retried request goes out again unchanged; one refused as overflow is rebuilt after a
                # ladder step (section 8).
                await self._settle_attempts(first)
                switched = None
                if batch:
                    selected = route
                    continue
                if refusal_retry:
                    refusal_retried = True
                    if refusal_memory.silent_refusal(terminal.message):
                        refused_request = request
                    retries, started, retry_error = 0, time.monotonic(), None
                    logger.warning(
                        "Model refused a request; sending it once more: session=%s detail=%s",
                        self.session_id,
                        terminal.message.error_message or "-",
                    )
                    selected = route
                    continue
                terminal = replace(terminal, partial=None)
                if drop_effort:
                    self._refuses_effort.add(_hop(route.endpoint))
                    logger.info(
                        "Request rejected; sending it without the reasoning effort nobody states for this model: "
                        "session=%s model=%s effort=%s detail=%s",
                        self.session_id, route.endpoint.model_id, request.reasoning_effort, terminal.message,
                    )
                    retries, started, retry_error = 0, time.monotonic(), None
                    selected = route
                    continue
                if rerender is not None:
                    await self._save_refusals()
                if rerender == "same":
                    if terminal.refusal.kind == "image":
                        if trial.switch:
                            switched = source, trial.switch
                        else:
                            trial.omitted.update(terminal.refusal.images)
                    selected = route
                    continue
                if rerender == "portable":
                    selected, portable = route, True
                    continue
                if rerender == "resolve":
                    if terminal.refusal.kind == "pin_unavailable":
                        refused = route.endpoint
                    continue
                if relieve:
                    ladder.refused = True
                    retries, started, retry_error = 0, time.monotonic(), None
                    continue
                retry_error = terminal
                retries += 1
                await self._scope.call(lambda: asyncio.sleep(delay))
        except (_Aborted, asyncio.CancelledError, GeneratorExit):
            aborted = True  # the cancelled run scope admits no further store write
            raise
        except BaseException as error:
            failure = error
            raise
        finally:
            if not aborted:
                # Invariant 4: the ledger, not each exit path, keeps the usage of attempts that did not become a
                # response row: a retry, a relief, a usage-only terminal, a refusal at admission, a failed commit.
                try:
                    await self._settle_attempts(first, error=failure)
                except _Aborted:
                    if failure is None:
                        raise

    async def _settle_attempts(self, first: int, *, error: Optional[BaseException] = None) -> None:
        """Every uncommitted conversation attempt since ``first`` with usage or optional cache facts:
        exactly one non-context ``ModelAttempt`` audit row. Missing usage is unknown, never zero.

        It is the one place that uncommitted usage is kept. ``error`` is why the model call ended, for an attempt that
        carries no provider error of its own (a response refused at admission, a failed commit).
        """
        for attempt in self._attempts[first:]:
            message = attempt.message
            if attempt.purpose != "conversation" or attempt.committed or attempt.audited:
                continue
            usage = message.usage if message is not None else None
            if usage is None and attempt.cache is None:
                continue
            attempt.audited = True
            cause = attempt.error
            if cause is not None:
                audit_error: Optional[str] = f"{cause.kind}: {cause.message}"
            elif error:
                audit_error = str(error)
            elif message is not None and message.stop_reason == "refusal":
                audit_error = f"refusal: {message.error_message}" if message.error_message else "refusal"
            else:
                audit_error = None
            payload: dict[str, Any] = {
                "version": 1,
                **({"usage": usage_to_dict(usage)} if usage is not None else {}),
                **({"cache": attempt.cache, "cache_state": list(self._cache_tracker.latest.values())}
                   if attempt.cache is not None else {}),
                "error": audit_error,
            }
            await self._audit("attempt", payload)
            self._unsettled_wire_facts.pop(id(attempt.cache), None)

    async def _commit_model_message(
        self,
        message: AssistantMessage,
        emit: Callable[..., Awaitable[None]],
        *,
        replied: bool,
        keep_open: bool = False,
        terminal_refusal: bool = False,
        discard_silent_final: bool = False,
        discard_blank_final: Optional[Callable[[], Awaitable[bool]]] = None,
    ) -> tuple[Optional[ContextEntry], bool]:
        """Commit the response and return whether it is final.

        A silent normal stop can be admitted as a retryable terminal without becoming a transcript final. The
        decision is made under the same lock as queued-input admission, so a concurrent steer still turns it into
        the ordinary non-final response path.
        """
        failed = message.stop_reason in {"error", "aborted"}
        natural_end = not message.tool_calls and not failed and not terminal_refusal
        line = None
        if natural_end and not message.refusal_quiet and self._closing is not None:
            async with self._lock:
                probe = not self.closed and not self._steers and not self._follow_ups
            if probe:
                line = await self._closing(message)

        async with self._lock:
            # The host may have been reading the transcript while real work arrived.
            # Decide once, here: a later arrival cannot change this response's flags.
            queue: Optional[deque[AgentInput]] = self._steers or self._follow_ups
            pending = tuple(queue) if natural_end else ()
            if queue is self._steers and self._steer_ready is not None:
                # A reservation alone must not supersede a completed answer.
                for index, item in enumerate(pending):
                    if not await self._steer_ready(item.message_id):
                        pending = pending[:index]
                        break
            if line is not None and not pending and not self._ctx.cancel.cancelled:
                # A closing line belongs to this attempt, never to the adapter's
                # pending inputs if the response or the line fails to commit.
                queue = None
                pending = (line,)
            final = not message.tool_calls and not pending and not failed
            if (final or failed) and not keep_open:
                self._open = False

        # A reply cut off at its output limit never completed, even with a pending input.
        superseded = bool(pending) and replied and message.stop_reason != "length"
        consumed = []
        row = None
        try:
            discard = final and (
                discard_silent_final or (discard_blank_final is not None and await discard_blank_final())
            )
            if not discard:
                row = await self._response(message, final=final, replied=replied, superseded=superseded)
            for item in pending:
                await self._consume_queued(queue, item, closes=message.stop_reason != "safety")
                if queue is self._steers:
                    consumed.append(item)
        finally:
            if row is not None and not self._consumer_closed:
                await emit(
                    MessageCommitted,
                    message_id=row.row_id,
                    context_seq=row.context_seq,
                    final=final,
                    superseded=superseded,
                )
                for item in consumed:
                    await emit(SteerApplied, message_id=item.message_id)
        return row, final

    async def _loop(
        self,
        system: str,
        emit: Callable[..., Awaitable[None]],
        selected: ModelSelection,
        *,
        transcript_resume: bool,
    ) -> RunEndReason:
        """``steerable``: the first request may take queued steers. Each later request may when the boundary before
        it drained them, so one that arrives before the request is sent still makes it (``_compose``)."""
        discard_silent_final = steerable = not transcript_resume
        first_selection: Optional[ModelSelection] = selected
        length_tool_retries = 0
        recovery, decision_id = refusal_memory.resume(self._rows, self.session_id, self._ctx.turn_id)
        repaired = decision_id is not None
        if recovery and recovery.notice and decision_id:
            self._pending_notice = (decision_id, recovery.notice)
        while True:
            malformed_recovery: Optional[tuple[ProviderError, dict[str, Tool], ContextEntry]] = None
            async with self._model(
                system, emit, first_selection, steerable=steerable and recovery is None,
                recovering=recovery is not None,
                transcript_resume=transcript_resume and first_selection is not None,
            ) as (terminal, tools):
                first_selection = None
                if isinstance(terminal, UnsupportedResume):
                    decided = self._outcome.primary("error")
                    await self._error(emit, "UnsupportedResume", terminal.message, "local", cause=decided)
                    return "error"
                if isinstance(terminal, ProviderError):
                    if recovery is not None:
                        # The adapter must not start another continuation for the changed request.
                        terminal = replace(terminal, continuable=False, pending_input_retry=False)
                    malformed = terminal.malformed_tool_calls
                    if terminal.partial is not None and malformed:
                        calls_by_id = {call.id: call for call in terminal.partial.tool_calls}
                        malformed_by_id = {item.id: item for item in malformed}
                        if (
                            terminal.partial.stop_reason == "error"
                            and len(malformed_by_id) == len(malformed)
                            and all(
                                item.id in calls_by_id and calls_by_id[item.id].name == item.name
                                for item in malformed
                            )
                        ):
                            replied = has_reply(terminal.partial)
                            response, _ = await self._commit_model_message(
                                terminal.partial, emit, replied=replied, keep_open=True
                            )
                            assert response is not None
                            malformed_recovery = (terminal, tools, response)
                    if malformed_recovery is None:
                        if terminal.partial is not None and not terminal.partial.content:
                            # A usage-only partial is attempt data, never context; the ledger audits it.
                            terminal = replace(terminal, partial=None)
                        reason = (
                            "context_exhausted"
                            if terminal.kind == "overflow"
                            else "aborted"
                            if terminal.kind == "aborted"
                            else "error"
                        )
                        decided = self._outcome.primary(reason)
                        # ``aborted`` is the loop's own cancellation and ``overflow`` says our request was too large;
                        # every other provider error is the source's.
                        origin = "local" if terminal.kind in {"aborted", "overflow"} else "source"
                        await self._error(
                            emit, terminal.kind, terminal.message, origin, cause=decided, provider_error=terminal
                        )
                        if terminal.partial is not None:
                            partial = (replace(terminal.partial, error_kind="overflow")
                                       if terminal.kind == "overflow" else terminal.partial)
                            row = await self._response(partial, final=False)
                            await emit(MessageCommitted, message_id=row.row_id, context_seq=row.context_seq, final=False)
                        return reason
                if malformed_recovery is None:
                    message = terminal.message
                    confirmed = self._attempts[-1].confirmed_refusal
                    was_recovery = recovery is not None
                    if recovery is not None:
                        # The notice belongs to the omission, even if the recovery ends silently.
                        # A further refusal also binds the surviving personal input.
                        if confirmed and recovery.personal:
                            message = replace(message, refusal_omitted=recovery.personal, refusal_notice=(
                                RefusalNotice(message.origin.provider, None, recovery.personal[0], plural=True)
                            ))
                        else:
                            message = replace(message, refusal_notice=recovery.notice)
                        recovery = None
                    elif confirmed and not self.closed:
                        view = _borrowed_context_view(self._rows)
                        visible = {row.row_id for unit in view.units for row, _ in unit.entries if row}
                        change = refusal_memory.repair(self._rows, visible, message.origin.provider)
                        if change:
                            message = replace(message, refusal_omitted=change.omitted, refusal_quiet=change.quiet,
                                              refusal_notice=change.notice if repaired or change.quiet else None)
                            if change.quiet:
                                # There is no question left to answer. End under the normal admission lock,
                                # unless a new delivery arrived in the meantime. It gets its own request.
                                _, final = await self._commit_model_message(message, emit, replied=True)
                                if final:
                                    return "completed"
                                steerable = True
                                continue
                            if not repaired:
                                # Commit the decision BEFORE another send. Keep later deliveries queued:
                                # neither the repeat nor its one recovery may answer for them by accident.
                                message = replace(message, refusal_recovery=change.decision(self._ctx.turn_id))
                                row = await self._response(message, final=False, replied=False)
                                if change.notice:
                                    self._pending_notice = (row.row_id, change.notice)
                                await emit(MessageCommitted, message_id=row.row_id, context_seq=row.context_seq, final=False)
                                recovery, repaired = change, True
                                continue
                    failed = message.stop_reason in {"error", "aborted"}
                    if not (message.tool_calls and message.stop_reason == "length"):
                        length_tool_retries = 0
                    if failed:
                        aborted = message.stop_reason == "aborted"
                        decided = self._outcome.primary("aborted" if aborted else "error")
                        await self._error(
                            emit,
                            message.stop_reason,
                            message.error_message or f"Model stopped with {message.stop_reason}.",
                            "local" if aborted else "source",
                            cause=decided,
                        )
                    # A normal stop with only private/blank content is a retryable source failure for Vibey. Do not
                    # commit it as a final (or feed it back as assistant context); the adapter resumes this transcript.
                    replied = not confirmed and (self._speaks_by_send or has_reply(message))
                    # A tool_use stop with only thinking or whitespace has no call to execute.
                    blank_stop = (not was_recovery and message.stop_reason in {"stop", "tool_use"}
                                  and _silent_stop(message) and not replied)
                    response, final = await self._commit_model_message(
                        message,
                        emit,
                        replied=replied,
                        terminal_refusal=confirmed,
                        discard_silent_final=discard_silent_final and blank_stop,
                        discard_blank_final=(
                            self._discard_blank_final if blank_stop and not discard_silent_final else None
                        ),
                    )
                    discarded_final = final and response is None
                    empty_reply = final and (not replied or discarded_final)
                    truncated_reply = final and message.stop_reason == "length"
                    if discarded_final:
                        decided = self._outcome.primary("error")
                        await self._error(
                            emit,
                            "empty_response",
                            f"Model stopped with {message.stop_reason} without a reply.",
                            "source",
                            cause=decided,
                            # Only the original attempt grants a continuation. A second
                            # blank final on a direct-reply Turn goes to the Retry-capable notice.
                            continuable=discard_silent_final,
                        )
                    elif empty_reply or truncated_reply:
                        decided = self._outcome.primary("error")
                        await self._error(
                            emit,
                            message.stop_reason if message.stop_reason in {"length", "refusal", "safety"} else "empty_response",
                            message.error_message or (
                                "The model reached its output limit before completing the reply."
                                if truncated_reply else f"Model stopped with {message.stop_reason} without a reply."
                            ),
                            "source",
                            cause=decided,
                        )
            if malformed_recovery is not None:
                recovery_error, tools, response = malformed_recovery
                message = recovery_error.partial
                assert message is not None
            # aclose failures are diagnostics, never a reason to discard the
            # committed response or skip its tools. Primary errors precede them.
            await self._flush_diagnostics(emit)
            end, skip = False, False
            for hook in self.hooks:
                decision = await self._hook(lambda: hook.after_model(deepcopy(message), self._ctx))
                if isinstance(decision, End):
                    end = True
                    break
                skip = skip or isinstance(decision, SkipTools)
            if malformed_recovery is not None:
                recovery_message = message
                malformed_ids = {call.id for call in recovery_error.malformed_tool_calls}
                skip_calls = {call_id: _MALFORMED_TOOL_CALL for call_id in malformed_ids}
                terminate, step_end = await self._calls(
                    recovery_message.tool_calls,
                    response,
                    tools,
                    emit,
                    skip=_SKIPPED if skip or end else None,
                    skip_calls=skip_calls,
                    persist_tool_start=recovery_message.stop_reason in ("error", "aborted"),
                )
                if end or step_end:
                    self._open = False
                    await self._error(
                        emit,
                        recovery_error.kind,
                        recovery_error.message,
                        "source",
                        cause=False,
                        provider_error=recovery_error,
                    )
                    return "ended_by_hook"
                if terminate:
                    self._open = False
                    await self._error(
                        emit,
                        recovery_error.kind,
                        recovery_error.message,
                        "source",
                        cause=False,
                        provider_error=recovery_error,
                    )
                    return "completed"
                await self._error(
                    emit,
                    recovery_error.kind,
                    recovery_error.message,
                    "source",
                    cause=True,
                    provider_error=recovery_error,
                )
                await self._drain_steers(emit)
                return "error"
            if message.tool_calls and message.stop_reason != "tool_use":
                reason = message.stop_reason
                skip_reason = (
                    "Tool call was truncated by the output limit; re-issue it with complete arguments."
                    if reason == "length"
                    else f"Tool call not executed because the model stopped with {reason}."
                )
                await self._calls(message.tool_calls, response, tools, emit, skip=skip_reason)
                if reason == "length":
                    if end:
                        return "ended_by_hook"
                    length_tool_retries += 1
                    # Reuse the bounded loop retry budget so an impossible
                    # tool call cannot spin forever after repeated truncation.
                    if self.closed or length_tool_retries > self.retry.max_retries:
                        self._open = False
                        decided = self._outcome.primary("error")
                        await self._error(
                            emit,
                            "length",
                            "The model repeatedly exceeded its output limit while emitting a tool call.",
                            "source",
                            cause=decided,
                        )
                        return "error"
                    await self._drain_steers(emit)
                    steerable = True
                    continue
                self._open = False
                if not failed:
                    decided = self._outcome.primary("error")
                    message_text = message.error_message or f"Model stopped with {reason}."
                    await self._error(emit, reason, message_text, "source", cause=decided)
                return "aborted" if message.stop_reason == "aborted" else "error"
            if failed:
                return "aborted" if message.stop_reason == "aborted" else "error"
            if not message.tool_calls:
                await self._save_state()
                if empty_reply or truncated_reply:
                    return "error"
                if end:
                    return "ended_by_hook"
                if final:
                    return "completed"
                steerable = True  # the pending input was committed behind this response
                continue

            terminate, step_end = await self._calls(
                message.tool_calls,
                response,
                tools,
                emit,
                skip=_SKIPPED if skip or end else None,
                persist_tool_start=message.stop_reason in ("error", "aborted"),
            )
            end = end or step_end
            if end:
                return "ended_by_hook"
            if terminate:
                return "completed"
            # Anthropic has not run these server tools yet. A steer after the client results would end its open
            # turn (and produce a 400), so admit it after the deferred result, not inside this continuation.
            steerable = not pending_hosted(message)
            if steerable:
                await self._drain_steers(emit)

    async def _consume_queued(self, queue: Optional[deque[AgentInput]], item: AgentInput, *, closes: bool = True) -> None:
        # Only the worker removes heads; admission only appends. Leave the head in place on
        # failure, and join a successful write through acknowledgement even if a concurrent
        # steer holds the lock for its admission callback when the consumer closes.
        async def commit() -> None:
            await self._consume(item)
            async with self._lock:
                if queue is not None:
                    assert queue[0] is item
                    queue.popleft()
                elif closes and not self._steers and not self._follow_ups:
                    self.closed = True

        await self._scope.call(commit, interruptible=False)

    async def _drain_steers(self, emit: Callable[..., Awaitable[None]]) -> None:
        applied = []
        try:
            while True:
                async with self._lock:
                    if not self._steers:
                        break
                    item = self._steers[0]
                if self._steer_ready is not None and not await self._steer_ready(item.message_id):
                    break  # Keep its place; check again before the next request.
                await self._consume_queued(self._steers, item)
                applied.append(item)
        finally:
            if not self._consumer_closed:
                for item in applied:
                    await emit(SteerApplied, message_id=item.message_id)

    async def _gate(
        self, call: ToolCallBlock, hooks: Sequence[Hooks]
    ) -> tuple[ToolCallBlock, Optional[ToolResult], bool]:
        """``before_tool``: the call as altered, the result when a hook denied or ended it, and whether one ended."""
        for hook in hooks:
            decision = await self._hook(lambda: hook.before_tool(call, self._ctx))
            if isinstance(decision, Deny):
                return call, ToolResult((text(decision.reason),), is_error=True), False
            if isinstance(decision, End):
                return call, ToolResult((text(_SKIPPED),), is_error=True), True
            if isinstance(decision, AlterArgs):
                call = replace(call, arguments=deepcopy(decision.arguments))
        return call, None, False

    @staticmethod
    def _groups(calls: Sequence[ToolCallBlock], tools: Mapping[str, Tool]) -> list[list[ToolCallBlock]]:
        """C-3 section 2: each maximal run of consecutive concurrent calls is one group, and every other call is a
        group of its own. A call to a tool that is not available runs nothing, so it never splits a group."""
        groups: list[list[ToolCallBlock]] = []
        joins = False
        for call in calls:
            tool = tools.get(call.name)
            concurrent = tool is None or getattr(tool, "concurrent", False) is True
            if concurrent and joins:
                groups[-1].append(call)
            else:
                groups.append([call])
            joins = concurrent
        return groups

    async def _calls(
        self,
        calls: Sequence[ToolCallBlock],
        response: ContextEntry,
        tools: Mapping[str, Tool],
        emit: Callable[..., Awaitable[None]],
        *,
        skip: Optional[str] = None,
        skip_calls: Optional[Mapping[str, str]] = None,
        persist_tool_start: bool = False,
    ) -> tuple[bool, bool]:
        """A response's calls, group after group (C-3 sections 2 and 3): whether a result terminates the run, and
        whether a hook ended it. ``skip`` settles every call with that text instead, one at a time, running none;
        ``skip_calls`` settles only the named calls and does not expose them as started work."""
        terminate = end = False
        for group in [[call] for call in calls] if skip is not None else self._groups(calls, tools):
            self._scope.check()
            # Every gate of the group runs before any of its calls starts: (call, result, whether after_tool runs).
            gated: list[tuple[ToolCallBlock, Optional[ToolResult], bool]] = []
            for original in group:
                call = deepcopy(original)
                call_skip = (skip_calls or {}).get(call.id)
                if skip is not None or call_skip is not None or end:
                    gated.append((call, ToolResult((text(call_skip or skip or _SKIPPED),), is_error=True), False))
                    continue
                call, result, ended = await self._gate(call, self.hooks)
                if result is None and call.name not in tools:
                    result = agy_builtin_result(call.name, tools)
                if result is None and call.name not in tools:
                    result = ToolResult((text(f"Tool {call.name} is not available."),), is_error=True)
                gated.append((call, result, not ended))
                end = end or ended
            running: dict[int, asyncio.Task[ToolResult]] = {}
            started_times: dict[int, tuple[float, str]] = {}
            try:
                for index, (call, result, _) in enumerate(gated):
                    if call.id not in (skip_calls or {}):
                        started_mono = time.monotonic()
                        started_iso = datetime.now(timezone.utc).isoformat()
                        started_times[index] = (started_mono, started_iso)
                        started_at_committed = False
                        if persist_tool_start and result is None and response.row_id:
                            record_started = getattr(self.store, "record_tool_started", None)
                            if callable(record_started):
                                started_at_committed = bool(
                                    await self._scope.call(
                                        lambda rs=record_started, cid=call.id, iso=started_iso: rs(
                                            self.session_id,
                                            response_id=response.row_id,
                                            call_id=cid,
                                            started_at=iso,
                                        ),
                                    )
                                )
                        await emit(
                            ToolStarted,
                            tool_call_id=call.id,
                            name=call.name,
                            preview=json.dumps(call.arguments, ensure_ascii=False)[:500],
                            started_at=started_iso,
                            started_at_committed=started_at_committed,
                        )
                    if result is None:
                        instance = CallInstance(response.session_id, response.row_id, response.context_seq, call.id)
                        running[index] = asyncio.create_task(self._execute(tools[call.name], call, instance, emit))
                # Results commit in call order. After an after_tool ``end``, the group's later calls have started
                # already: they still pass after_tool and commit their real results.
                for index, (call, result, after) in enumerate(gated):
                    if index in running:
                        result = await running[index]
                    if after:
                        for hook in self.hooks:
                            decision = await self._hook(lambda: hook.after_tool(call, result, self._ctx))
                            if isinstance(decision, End):
                                end = True
                                break
                            if isinstance(decision, AlterResult):
                                result = decision.result
                    await self._commit_result(
                        call,
                        result,
                        emit,
                        emit_finished=call.id not in (skip_calls or {}),
                        response_id=response.row_id,
                        started=started_times.get(index),
                    )
                    terminate = terminate or result.terminate
            finally:
                await self._join(running.values())
        return terminate, end

    @staticmethod
    async def _join(calls: Iterable[asyncio.Task]) -> None:
        """No call outlives its batch: the calls still running are cancelled, and every one is awaited."""
        calls = tuple(calls)
        for task in calls:
            if not task.done():
                task.cancel()
        joined = asyncio.gather(*calls, return_exceptions=True)
        try:
            await asyncio.shield(joined)
        except asyncio.CancelledError:
            await joined
            raise

    async def _commit_result(
        self,
        call: ToolCallBlock,
        result: ToolResult,
        emit: Callable[..., Awaitable[None]],
        *,
        emit_finished: bool = True,
        response_id: Optional[str] = None,
        started: Optional[tuple[float, str]] = None,
    ) -> None:
        message = ToolResultMessage(call.id, call.name, result.content, result.is_error, hosted=result.hosted)
        validate_message_append(self._rows, session_id=self.session_id, kind="tool_result", message=message)
        await self._save_state()
        display_facts: Optional[dict[str, Any]] = None
        if emit_finished and response_id and started is not None:
            started_mono, started_iso = started
            ended_iso = datetime.now(timezone.utc).isoformat()
            duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))
            display_facts = {
                "started_at": started_iso,
                "ended_at": ended_iso,
                "duration_ms": duration_ms,
            }
        commit_with_facts = getattr(self.store, "append_tool_result_with_display_facts", None)
        if callable(commit_with_facts) and display_facts is not None:
            row = await self._scope.call(
                lambda: commit_with_facts(
                    self.session_id,
                    deepcopy(message),
                    details=deepcopy(result.details),
                    response_id=response_id,
                    display_facts=display_facts,
                ),
                interruptible=False,
            )
            facts_committed = True
        else:
            row = await self._scope.call(
                lambda: self.store.append_tool_result(self.session_id, deepcopy(message), details=deepcopy(result.details)),
                interruptible=False,
            )
            facts_committed = False
        self._rows.append(row)
        if emit_finished:
            await emit(
                ToolFinished,
                tool_call_id=call.id,
                event_id=row.row_id,
                is_error=result.is_error,
                watch_id=result.details.get("watch_id"),
                display_facts_committed=facts_committed,
            )

    async def _execute(
        self,
        tool: Tool,
        call: ToolCallBlock,
        instance: Optional[CallInstance],
        emit: Callable[..., Awaitable[None]],
    ) -> ToolResult:
        # Progress is a latest-tail value, not an unbounded buffer of tool output.
        updates: asyncio.Queue[str] = asyncio.Queue(maxsize=1)

        def progress(tail: str) -> None:
            if updates.full():
                updates.get_nowait()
            updates.put_nowait(tail)

        ctx = ToolContext(
            self.session_id,
            call.id,
            instance,
            self.cwd,
            dict(self.env),
            self._ctx.cancel,
            on_progress=progress,
            person_waiting_since=lambda: next((i.person_at for i in self._steers if i.person_at is not None), None),
            defer_command_path=self.defer_command_path,
        )
        async def execute():
            from core.speech_route import ENV, shell_call

            ctx.env.pop(ENV, None)
            to_user = getattr(self, '_speaks_by_send', False)
            # A partner can speak in a room of a chat app from any Turn, also where its final message is what the user reads.
            if (instance and (to_user or getattr(self, '_speaks_in_apps', False)) and call.name in ('bash', 'powershell')):
                from dataclasses import replace

                if (call.arguments or {}).get('watch') is True:
                    return await tool.execute(call.arguments, replace(ctx, env={**ctx.env, ENV: ''}))
                with shell_call(ctx.env, self._ctx.turn_id, instance, to_user=to_user) as env:
                    return await tool.execute(call.arguments, replace(ctx, env=env))
            return await tool.execute(call.arguments, ctx)

        execution = asyncio.create_task(self._scope.call(execute))
        update = None
        try:
            while not execution.done() or not updates.empty():
                update = asyncio.create_task(updates.get())
                ready, _ = await asyncio.wait({execution, update}, return_when=asyncio.FIRST_COMPLETED)
                if update in ready:
                    await emit(ToolProgress, tool_call_id=call.id, tail=update.result())
                    update = None
                elif execution.done():
                    break
            return await execution
        except (_Aborted, asyncio.CancelledError):
            raise
        except Exception as error:
            # Tools are an explicit failure boundary; preserve the error as a
            # model-visible result so the next call can correct its arguments.
            logger.exception("Tool execution failed: %s", call.name)
            message = str(error) or f"{type(error).__name__}: tool execution failed."
            return ToolResult((text(message[:500]),), is_error=True)
        finally:
            for task in (update, execution):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (update, execution) if task is not None), return_exceptions=True)
            # Release failure is supplementary to a tool's cancellation or
            # result. The final sweep alone arbitrates a still-leaked process.
            # A user abort is recorded as such, so bash and recovery report "Command aborted".
            release_reason = "aborted" if self._ctx.cancel.cancelled else "killed"
            await self._cleanup(
                lambda: self.jobs.kill_foreground(self.session_id, tool_call_id=call.id, reason=release_reason)
            )

    # --- C-9 context management (agent-core-contracts/context.md) ---------------
    #
    # The ordering and ownership invariants are context.md section 10 (1-6), the one statement of them. Their
    # owners here: ``_compose``, ``_side_request``, and ``_minimal`` (1, requests composed and budgeted;
    # ``_compaction`` is the one builder of checkpoint rows), ``_side_tool`` (2, the side turn's tool pipeline,
    # C-10 section 7), ``_commit_context`` (3), ``self._attempts`` with ``_settle_attempts`` and ``side_turn``'s
    # one audit (4), ``harness.context.budget`` (5), and ``_model`` (6, admission).

    def _cache_cold(self, request: ModelRequest) -> bool:
        """The provider cache of the request's route has gone unused longer than it stays warm (section 3).

        Its use is the latest model call's end or response row's commit served by the route's upstream cache
        (``_cache_of``), so a long response counts as use until it ends, and a restarted Agent reads the rows. A route
        with no use in the Session yet takes the latest use of any route: every error leans toward a warm cache. The
        row also retains the served Source identity for canonical replay and scrubbing, but this C-9 clock intentionally
        keys by provider/model.
        """
        return cache_cold(request, self._rows, now=self.context.clock(), last_model_at=self._last_model_at)

    async def _image_sizes(self, request: ModelRequest) -> Mapping[str, int]:
        """Look up raw stored byte sizes for images in ``request`` off the event loop.

        Returns an empty mapping with zero I/O when images are unsupported, absent,
        or the host does not expose ``image_sizes``.
        """
        if self.context is None or not request.supports_images:
            return {}
        tokens = request_image_tokens(request.messages)
        if not tokens:
            return {}
        host = self.context.host
        lookup = getattr(host, "image_sizes", None) if host is not None else None
        if not callable(lookup):
            return {}
        unique = tuple(dict.fromkeys(tokens))
        try:
            if inspect.iscoroutinefunction(lookup):
                found = await self._scope.call(lambda: lookup(unique))
            else:
                found = await self._scope.call(lambda: asyncio.to_thread(lookup, unique))
        except (_Aborted, asyncio.CancelledError):
            raise
        except Exception:
            logger.warning("Failed to look up context image sizes; using count-only guardrail", exc_info=True)
            return {}
        return found if isinstance(found, Mapping) else {}

    async def _prepare_conversation(
        self, system: str, selected: ModelSelection, ladder: _Ladder | None = None,
    ) -> _PreparedConversation:
        """Compose and budget before any context transition; also used by dry_tick."""
        rows = (ladder.project(self._rows, self.session_id)
                if ladder and (ladder.drop is not None or ladder.edits) else tuple(self._rows))
        view, history, anchor = await self._scope.call(lambda: read_in_worker(
            conversation_history, rows, self.context is not None,
        ))
        reset = view.reset
        injected_reset = False
        if (history and isinstance(history[0], UserMessage) and reset is not None
                and reset.session_id == self.session_id and not view.reset_answered):
            instant = datetime.fromtimestamp(reset.created_at or 0, timezone.utc)
            example = example_query(  # Only a partner is reset.
                self.session_id, reset.context_seq, partner=True, until=instant.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            )
            example_hint = f" For example:\n{example}" if example is not None else ""
            line = (
                f"[Harness: conversation reset by the user at {format_harness_time(instant.astimezone())}. "
                "Nothing said before this point is in your context. Your memory directory still holds what you wrote "
                f"down. The earlier messages of this conversation are stored in {record_place(self.session_id, partner=True)}; "
                f"read them with `vibe data query`.{example_hint}\n"
                "Read what you need for the message below, and no more than that.]"
            )
            first = history[0]
            if first.content and isinstance(first.content[0], TextBlock):
                head, *tail = first.content
                rendered = replace(first, content=(replace(head, text=f"{line}\n{head.text}"), *tail))
            else:
                rendered = replace(first, content=(text(line), *first.content))
            history = (rendered, *history[1:])
            injected_reset = True
        request, tools = await self._request(
            system, selected, owned_messages=(*clone_messages(self._rehydrated()), *history),
        )
        image_sizes = await self._image_sizes(request) if self.context is not None else {}
        # C-9 has no user hooks. Unless we also inserted a reset notice or rehydrated state,
        # its budget transcript is already the read-only history of this request, including edits.
        transcript = view.messages if self.context is not None else None
        accounting = (transcript if transcript is not None and self.rehydrate is None and not injected_reset
                      else request.messages)
        plan, measured_tokens = (
            budget_with_tokens(
                request,
                selected.capabilities,
                transcript=transcript,
                anchor=anchor,
                image_sizes=image_sizes,
            )
            if transcript is not None else (None, None)
        )
        saved = self._checkpoint_lengths
        if saved is not None and plan is not None:
            now = self.context.clock()
            if (not isinstance(saved, Mapping) or saved.get("action") not in ("lower", "grow", "cool")
                    or type(saved.get("at")) not in (float, int)
                    or not now - CHECKPOINT_LENGTH_COOLDOWN_S < saved["at"] <= now
                    or saved.get("key") != self._length_key(request, selected, view, plan)):
                self._checkpoint_lengths = None
        return _PreparedConversation(request, tools, view, rows, accounting, plan, measured_tokens, image_sizes)

    def _normal_cut(
        self,
        view: ContextView,
        plan: Budget,
        *,
        image_sizes: Optional[Mapping[str, int]] = None,
    ) -> Optional[int]:
        if plan.over_image_guardrail:
            return normal_cut(
                view.units,
                plan.keep,
                turn_inputs=self._turn_inputs,
                pinned=view.pinned,
                keep_image_bytes=KEEP_IMAGE_BYTES,
                image_sizes=image_sizes,
            )
        return normal_cut(view.units, plan.keep, turn_inputs=self._turn_inputs, pinned=view.pinned)

    def _length_key(self, request: ModelRequest, selected: ModelSelection, view: ContextView, plan: Budget) -> str:
        # Not a head sequence: new inputs must not clear a failure in the same checkpoint window.
        endpoint = request.endpoint
        values = (
            endpoint.provider, endpoint.protocol, endpoint.model_id, endpoint.source_id, endpoint.source_identity,
            request.reasoning_effort, sorted(selected.capabilities.reasoning_efforts), plan.window, plan.input_limit,
            request.max_tokens, checkpoint_output_limit(selected.capabilities, self.max_tokens), self._carry_projection,
            view.compaction.row_id if view.compaction else None, view.reset.row_id if view.reset else None,
        )
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()

    def _context_transition(
        self, request: ModelRequest, view: ContextView, plan: Budget, ladder: _Ladder,
        *, minimal_checked: bool = False, image_sizes: Optional[Mapping[str, int]] = None,
    ) -> ContextTransition | None:
        """Select the next effect without applying it, for both live and dry preparation."""
        if (not plan.can_fit and not minimal_checked) or ladder.refused:
            return "context_relief"
        if self.context.clear_tool_results and (
            plan.est >= CLEAR_SOFT_RATIO * plan.threshold or self._cache_cold(request)
        ) and clearable_results(view):
            return "clear_tool_results"
        if self._cooling:
            return None if plan.can_fit else "context_relief"
        if (plan.est >= plan.threshold or plan.over_image_guardrail or self._condense) and not ladder.compacted and not self._stopped:
            if self._normal_cut(view, plan, image_sizes=image_sizes) is not None:
                return "checkpoint"
        if plan.fits or ((ladder.summary_failed or self._stopped) and plan.can_fit):
            return None
        return "context_relief"

    async def _compose(
        self,
        system: str,
        selected: ModelSelection,
        emit: Callable[..., Awaitable[None]],
        ladder: _Ladder,
        *,
        steerable: bool = False,
    ) -> _PreparedConversation:
        """Prepare, apply any required context transition, and prepare again.

        ``steerable``: a steer queued since the last boundary, while the route was resolved, an attempt was retried,
        or the context was compacted, enters the request about to be sent (C-3 section 4).
        """
        while True:
            if steerable:
                await self._drain_steers(emit)
            prepared = await self._prepare_conversation(system, selected, ladder)
            if prepared.budget is None or not await self._stage(
                system,
                selected,
                prepared.request,
                prepared.view,
                prepared.budget,
                emit,
                ladder,
                image_sizes=prepared.image_sizes,
            ):
                return prepared

    async def _stage(
        self,
        system: str,
        selected: ModelSelection,
        request: ModelRequest,
        view: ContextView,
        plan: Budget,
        emit: Callable[..., Awaitable[None]],
        ladder: _Ladder,
        *,
        image_sizes: Optional[Mapping[str, int]] = None,
    ) -> bool:
        """C-9 on the final request (sections 3 and 8); True when it changed the context.

        Whether the run still takes checkpoints is read from its live bound at every decision, never kept: a
        checkpoint attempt in this pass can use it up.
        """
        if ladder.drop is not None or ladder.edits:
            # No checkpoint, clearing or local edit may publish on top of a provisional view. A new steer
            # was committed on the real rows; on recompose it follows the same retained prefix.
            if not ladder.refused and plan.can_fit:
                return False
            refused, ladder.refused = ladder.refused, False
            await self._prefetch_typed(view)
            if await self._reduce_context(system, selected, request, view, plan, emit, refused=ladder):
                return True
            raise self._exhausted(request, view, plan, kind=self._cause(view, plan, refused=refused))
        pending = None
        if self._check_for_work:
            self._check_for_work = False
            pending = await self._pending_checkpoint(system, request, selected, view, plan)
        transition = self._context_transition(request, view, plan, ladder, image_sizes=image_sizes)
        wished = self._condense and transition == "checkpoint" and plan.est < plan.threshold and not plan.over_image_guardrail
        if transition != "clear_tool_results":
            self._condense = False  # Asked for once.
        if transition is None and pending is None:
            return False
        # A compaction may follow: read memo input off the event loop only on
        # the live effect path. Dry preparation stops at the decision above.
        if transition != "clear_tool_results":
            await self._prefetch_typed(view)
        if wished:
            # Nothing is full, so if it fails the request goes out as it is: no smaller try, no drop. And nothing of it
            # counts against the checkpoint that comes when something is: not this run's bound, not the length of a
            # reply, no work saved for a later run to take up.
            ladder.compacted = True
            turn = self._checkpoint_turn(request, selected, view, plan, self._normal_cut(view, plan), mode="normal", reason="threshold")
            turn, before = replace(turn, length_key=None, freeze=None), self._unproductive
            done = self.side_turn_fits(turn, selected, system=system) and (await self._checkpoint(system, selected, turn, emit)).ok
            self._unproductive = before
            return done
        if not plan.can_fit:
            _, minimal = await self._minimal(system, selected, request, view, plan, carry=False)
            if not minimal.can_fit:
                # Not even the request the drop would leave (its row and the last unit, without the previous
                # checkpoint's text) can fit: moving the conversation out cannot help. The newest tool batch is cut
                # to fit (section 3); anything else is (d), and the provider never sees it.
                rest = minimal.est - self._batch_tokens(view, minimal)
                room = minimal.input_limit - minimal.output - rest
                if await self._fit_batch(view, minimal, (room - minimal.margin, room)):
                    return True
                raise self._exhausted(request, view, plan, kind=self._cause(view, minimal))
            # The minimal check is admission, not a replacement for the normal
            # clear/checkpoint ladder. Keep that order even on oversized input.
            transition = self._context_transition(
                request, view, plan, ladder, minimal_checked=True, image_sizes=image_sizes,
            )
        refused, ladder.refused = ladder.refused, False
        if pending is not None:
            # As for a fresh checkpoint, an overflowing normal request still gets the smaller
            # retry. A resumed rolling attempt already occupies a place on that ladder.
            normal = pending.detail.mode == "normal"
            probing = normal and pending.detail.reason == "threshold" and self._length_action == "grow"
            try:
                outcome = await self._checkpoint(system, selected, pending, emit, plan=plan, image_sizes=image_sizes)
            except _ResumeUnavailable as exc:
                await self._discard_checkpoint()
                await emit(CompactionFailed, reason=pending.detail.reason, error=str(exc))
                ladder.refused = refused
                return True  # recompose, with the resume check already spent and the ladder untouched
            ladder.compacted = True
            if not normal:
                # A roll refused for its size is followed by the trimmed checkpoint alone, as in ``_shrink``.
                ladder.rolls, ladder.trimmed = MAX_ROLLS if pending.skip_units or outcome.overflow else 1, bool(pending.skip_units)
                if outcome.overflow:
                    ladder.refused_roll = self._roll_size(system, selected, pending, view)
            if outcome.ok:
                return True
            if probing and not outcome.overflow and plan.can_fit and not refused:
                return False  # an optional output probe says nothing about a smaller summary
            ladder.summary_failed = not outcome.overflow or ladder.trimmed
            if ladder.summary_failed and plan.can_fit and not refused:
                return False
            return await self._shrink(
                system, selected, request, view, plan, emit, ladder, refused=refused,
                retry_cut=pending.freeze.cut if not ladder.summary_failed else None, image_sizes=image_sizes,
            )
        if transition == "clear_tool_results":
            await self._commit_context([("context_edit", clear_edit(target)) for target in clearable_results(view)])
            return True
        shrink = refused
        retry_cut = None
        if not shrink:
            if transition == "checkpoint":
                cut = self._normal_cut(view, plan, image_sizes=image_sizes)
                if cut is not None:
                    ladder.compacted = True
                    turn = self._checkpoint_turn(request, selected, view, plan, cut, mode="normal", reason="threshold")
                    if not self.side_turn_fits(turn, selected, system=system):
                        shrink = True  # no fork can take the whole context: the ladder from (b)
                    else:
                        probing = self._length_action == "grow"
                        outcome = await self._checkpoint(
                            system, selected, turn, emit, plan=plan, image_sizes=image_sizes,
                        )
                        if outcome.ok:
                            return True
                        # Refusing the optional probe says nothing about a smaller rolling request.
                        # Keep that path open if the provider then refuses the parent for overflow.
                        if probing and not outcome.overflow and plan.can_fit:
                            return False
                        # A checkpoint request that overflowed means the whole context cannot fit a fork (b).
                        shrink, ladder.summary_failed = outcome.overflow, not outcome.overflow
                    if shrink:
                        retry_cut = cut
            if not shrink and plan.fits:
                return False
            # With no checkpoint request left to try, a request that can fit at all is sent; the provider judges.
            if not shrink and (ladder.summary_failed or self._stopped) and plan.can_fit:
                return False
        return await self._shrink(
            system, selected, request, view, plan, emit, ladder, refused=refused, retry_cut=retry_cut,
            image_sizes=image_sizes,
        )

    @property
    def _stopped(self) -> bool:
        """The per-Run bound gates all checkpoints, including mandatory overflow recovery."""
        return self._unproductive >= UNPRODUCTIVE_CHECKPOINTS

    @property
    def _length_action(self) -> str | None:
        return self._checkpoint_lengths["action"] if self._checkpoint_lengths else None

    @property
    def _cooling(self) -> bool:
        """Skip optional probes and take a different view if overflow requires relief."""
        return self._length_action == "cool"

    async def _minimal(
        self,
        system: str,
        selected: ModelSelection,
        request: ModelRequest,
        view: ContextView,
        plan: Budget,
        *,
        carry: bool,
    ) -> tuple[ModelRequest, Budget]:
        """Section 8 (d): the request that would remain with everything but the last unit moved out, and its budget.

        The drop's own row for that cut (its state included, the input of a turn it splits kept, and the previous
        checkpoint's text when ``carry``), uncommitted, projected and composed like the conversation's next request
        (invariant 1); budgeted with no anchor, whose history is gone.
        """
        if len(view.units) < 2:
            return request, plan  # nothing can move out
        cut = len(view.units) - 1
        hosted = await self._hosted(view, cut)
        dropped = await self._dropped(view, cut, carry=carry, window=plan.window)
        payload, after = await self._compaction(request, view, plan, cut, **dropped, hosted=hosted)
        minimal, _ = self._built(system, selected, messages=self._carried(after))
        return minimal, budget(minimal, selected.capabilities, transcript=after.messages)

    def _carried(self, view: ContextView) -> tuple[Message, ...]:
        """What a conversation request carries for ``view``: the rehydrated state, then the projected context."""
        return (*self._rehydrated(), *view.messages)

    async def _dropped(self, view: ContextView, cut: int, *, carry: bool, window: int) -> dict[str, Any]:
        """A dropped row's fields (section 8 c): no model call. When ``carry``, the previous now and mind,
        still-recent skills resolved as for a normal checkpoint, and a memo that keeps every message, the new ones
        included, no one choosing among them; otherwise all of it left out, and said so."""
        previous = view.compaction.payload if view.compaction is not None else {}
        text = previous.get("checkpoint", "")
        fields: dict[str, Any] = {
            "mode": "dropped",
            "reason": "overflow",
            "checkpoint": text if carry else "",
            "checkpoint_omitted": self._carryable(view) and not carry,
            "summarizer": None,
            "usage": None,
        }
        if carry:
            mind = previous.get("mind") or ""
            fields.update(
                mind=mind,
                mind_shown=self._mind_shown(mind, window),
                memo=fit_memo(self._memo_list(view, cut).select(None), memo_budget(window)),
                skills=await self._carried_skills(view, cut, window, previous_only=True),
            )
        return fields

    @staticmethod
    def _carryable(view: ContextView) -> bool:
        """Whether the latest checkpoint has anything a drop could carry: its now, mind, memo, or skills."""
        previous = view.compaction.payload if view.compaction is not None else {}
        return any(previous.get(key) for key in ("checkpoint", "mind", "memo", "skills_carried"))

    async def _carries(
        self, system: str, selected: ModelSelection, request: ModelRequest, view: ContextView, plan: Budget
    ) -> bool:
        """Whether a drop keeps the previous checkpoint and the user's messages it moves out (section 8 c): only when
        the request the drop would leave, carrying them, can fit this route. A checkpoint written on a larger route
        may not. When what it carries cannot be gathered (the host could not say which inputs a person typed), the
        drop leaves it out rather than stop the run: the ladder must still free the room."""
        if len(view.units) < 2:
            return True  # nothing moves out
        try:
            return (await self._minimal(system, selected, request, view, plan, carry=True))[1].can_fit
        except (_Aborted, asyncio.CancelledError):
            raise
        except Exception:
            logger.warning("Cannot gather what a drop would carry; dropping without it", exc_info=True)
            return False

    async def _shrink(
        self,
        system: str,
        selected: ModelSelection,
        request: ModelRequest,
        view: ContextView,
        plan: Budget,
        emit: Callable[..., Awaitable[None]],
        ladder: _Ladder,
        *,
        refused: bool,
        retry_cut: Optional[int],
        image_sizes: Optional[Mapping[str, int]] = None,
    ) -> bool:
        """The overflow ladder (section 8), one loop; True when a step changed the context, False to send as it is.

        Every step reads the run's bound live (section 10), as the stage does, so a checkpoint attempt here can use it
        up: from then on no checkpoint is tried, a request that can fit and the provider has not refused is sent as it
        is, and any other moves on to the drop.
        """
        units = view.units
        while True:
            stopped = self._stopped
            if stopped and not refused and retry_cut is None and plan.can_fit:
                return False
            if not stopped and not self._cooling and not ladder.summary_failed and not ladder.compacted:
                ladder.compacted = True
                cut = self._normal_cut(view, plan, image_sizes=image_sizes)
                turn = (
                    None
                    if cut is None
                    else self._checkpoint_turn(request, selected, view, plan, cut, mode="normal", reason="overflow")
                )
                if turn is not None and self.side_turn_fits(turn, selected, system=system):
                    outcome = await self._checkpoint(
                        system, selected, turn, emit, plan=plan, image_sizes=image_sizes,
                    )
                    if outcome.ok:
                        return True
                    ladder.summary_failed = not outcome.overflow
                if not ladder.summary_failed:
                    retry_cut = cut
                continue
            if not stopped and not ladder.summary_failed and ladder.rolls < MAX_ROLLS:
                def rolling(cut: int) -> SideTurn:
                    return self._checkpoint_turn(request, selected, view, plan, cut, mode="rolling", reason="overflow")

                cut = rolling_cut(
                    units,
                    lambda cut: self.side_turn_fits(rolling(cut), selected, system=system),
                    turn_inputs=self._turn_inputs,
                    pinned=view.pinned,
                )
                if cut is None:
                    ladder.rolls = MAX_ROLLS
                    continue
                ladder.rolls += 1
                turn = rolling(cut)
                outcome = await self._checkpoint(system, selected, turn, emit)
                if outcome.ok:
                    return True
                if outcome.overflow:  # the provider counts more than twice what we do
                    ladder.rolls, ladder.refused_roll = MAX_ROLLS, self._roll_size(system, selected, turn, view)
                else:
                    ladder.summary_failed = True
                continue
            if not ladder.trimmed and not ladder.summary_failed and (not stopped or ladder.refused_roll is not None):
                # Only now a checkpoint that leaves messages out, and says which: a roll loses nothing, a drop more.
                if not refused and retry_cut is None and plan.can_fit:
                    return False
                ladder.trimmed = True
                cut = self._normal_cut(view, plan, image_sizes=image_sizes)
                recent = None if cut is None else self._recent_checkpoint(
                    system, selected, request, view, plan, cut, refused_roll=ladder.refused_roll,
                )
                if recent is not None:
                    outcome = await self._checkpoint(system, selected, recent, emit)
                    if outcome.ok:
                        return True
                    ladder.summary_failed = True
                continue
            if await self._reduce_context(
                system, selected, request, view, plan, emit, refused=ladder if refused else None,
            ):
                return True
            if refused or not plan.can_fit:
                raise self._exhausted(request, view, plan, kind=self._cause(view, plan, refused=refused))
            return False

    def _unanswered_cut(self, through: int) -> bool:
        """Only a successor already in the sent view can count, never the partial just committed."""
        for row in reversed(self._rows):
            if row.context_seq > through:
                continue
            if row.kind == "compaction":
                return row.payload.get("mode") == "dropped" and not is_conversation_reset(row)
            if row.kind == "context_edit" and row.payload.get("reason") == "fit_tool_result":
                return True
            if (row.kind == "response" and row.message.error_kind != "overflow"
                    and row.message.stop_reason not in ("error", "aborted", "refusal")
                    and (has_reply(row.message) or row.message.tool_calls)):
                return False
        return False

    async def _publish_relief(self, ladder: _Ladder, emit: Callable[..., Awaitable[None]]) -> None:
        if ladder.drop is not None:
            await emit(CompactionStarted, reason="overflow")
        rows = await self._commit_context(ladder.pending())
        ladder.drop = None
        ladder.edits.clear()
        if rows[0].kind == "compaction":
            await self._drop_finished(rows[0], emit)

    async def _reduce_context(
        self, system: str, selected: ModelSelection, request: ModelRequest, view: ContextView, plan: Budget,
        emit: Callable[..., Awaitable[None]], *, refused: _Ladder | None, terminal: bool = False,
    ) -> bool:
        """One mechanical step. Each legal cut removes at least one non-Turn unit; steers add only kept inputs.
        Once none can move, only the newest batch can shrink, with its own bounded allowance.
        """
        pending = None if terminal else refused
        cut = half_cut(view.units, turn_inputs=self._turn_inputs, pinned=view.pinned, movable=refused is not None)
        if cut is not None:
            carry = await self._carries(system, selected, request, view, plan)
            # No automatic retry will judge an interruption. Compare like-for-like projections, not the
            # provider's usage anchor. If the memo framing costs the saving, try the last legal cut once.
            before = messages_tokens(view.messages, extra=plan.extra) if terminal else None
            for candidate in dict.fromkeys((cut, len(view.units) - 1)):
                if await self._drop(request, view, plan, candidate, emit, carry=carry, smaller_than=before, pending=pending):
                    return True
        if refused is None or refused.batch_halvings >= MAX_BATCH_HALVINGS:
            return False
        batch = self._batch_tokens(view, plan)
        room = batch // 2
        if terminal:
            # A partial already belongs to the next history. Do not replace a whole result with a note
            # unless the saving can cover that newly committed response too.
            latest = self._rows[-1] if self._rows else None
            extra = (message_tokens(latest.message, extra=plan.extra)
                     if latest and latest.context_seq > view.context_seq and latest.kind == "response" else 0)
            room = min(room, batch - extra - 1)
            if batch - extra <= notes_tokens([entry.message for entry, _ in self._newest_batch(view)], extra=plan.extra):
                return False
        if not await self._fit_batch(view, plan, (room,), floor=True, pending=pending):
            return False
        refused.batch_halvings += 1
        return True

    @staticmethod
    def _newest_batch(view: ContextView) -> list[tuple[ContextEntry, Message]]:
        """The committed results of the newest unit when it is a tool batch, as the model reads them."""
        last = view.units[-1] if view.units else None
        if last is None or last.lead.kind != "response":
            return []
        return [(entry, message) for entry, message in last.entries[1:] if entry is not None]

    def _batch_tokens(self, view: ContextView, plan: Budget) -> int:
        return sum(message_tokens(message, extra=plan.extra) for _, message in self._newest_batch(view))

    async def _fit_batch(
        self, view: ContextView, plan: Budget, rooms: Sequence[int], *, floor: bool = False, pending: _Ladder | None = None,
    ) -> bool:
        """Section 3: cut the newest tool batch, which nothing can move out, to the first of ``rooms`` (tokens) it can
        fit, or with ``floor`` to its notes when none can; True when it committed the cuts as ``fit_tool_result``
        edits.

        Water-filling over the batch's whole outputs (the rows keep them): the largest results are cut to one cap,
        each saying so. A batch that cannot fit any room is left as it is, for the stop.
        """
        results = self._newest_batch(view)
        if not results:
            return False
        originals = [entry.message for entry, _ in results]
        if floor:
            rooms = (*rooms, notes_tokens(originals, extra=plan.extra))
        for room in rooms:
            texts = fit_batch(originals, room, extra=plan.extra)
            if texts is not None:
                break
        else:
            return False
        # Only what changes what the model reads: a stage that cut nothing new leaves the stop to decide.
        edits = [
            ("context_edit", fit_edit(entry, cut))
            for (entry, message), cut in zip(results, texts)
            if cut is not None and (not floor or entry.row_id not in view.omitted) and message.content != (text(cut),)
        ]
        if not edits:
            return False
        if pending is None:
            await self._commit_context(edits)
        else:
            pending.edits.update((edit["target_event_id"], edit) for _, edit in edits)
        return True

    def _cause(self, view: ContextView, measured: Budget, *, refused: bool = False) -> str:
        """What a stop names as too large when nothing more can move out (section 8 d), decided by measurement.

        At a local limit, name a part of the newest unit only when the request without it fits. For a provider
        refusal the excess is unknown: use the same route weight as the cut to tell whether results are still
        above their notes. Once at their notes, the step itself is too large.
        """
        last = view.units[-1] if view.units else None
        if last is None:
            return "context_exhausted"
        if last.lead.kind == "input":
            if refused:
                return "context_exhausted"
            without = measured.est - message_tokens(last.messages[0], extra=measured.extra) + measured.output
            return "input_too_large" if without <= measured.input_limit else "context_exhausted"
        results = self._batch_tokens(view, measured)
        if refused:
            originals = [entry.message for entry, _ in self._newest_batch(view)]
            at_notes = results <= notes_tokens(originals, extra=measured.extra)
            return "step_too_large" if at_notes else "tool_output_too_large"
        rest = measured.est - results + measured.output
        if rest <= measured.input_limit:
            return "tool_output_too_large"  # the results, even at their notes, are the excess
        if rest - message_tokens(last.messages[0], extra=measured.extra) <= measured.input_limit:
            return "step_too_large"  # the step itself: its tool-call arguments or text
        return "context_exhausted"

    def _exhausted(
        self, request: ModelRequest, view: ContextView, plan: Budget, *, kind: str = "context_exhausted"
    ) -> _Exhausted:
        """Section 8 (d): what fills the request, for the user's stop message, and the error's ``kind`` (``_cause``)."""
        last = view.units[-1] if view.units else None
        last_tokens = unit_tokens(last, extra=plan.extra) if last is not None else 0
        parts = [
            ContextPart("system", text_tokens(request.system, extra=plan.extra)),
            ContextPart("tools", request_tokens("", request.tools, (), native_hosted_tools(request), extra=plan.extra)),
            ContextPart("history", max(0, messages_tokens(request.messages, extra=plan.extra) - last_tokens)),
        ]
        if last is not None:
            name = "current_request" if last.lead.kind == "input" else "latest_tool_batch"
            parts.append(ContextPart(name, last_tokens))
        parts.append(ContextPart("output", plan.output + plan.margin))
        return _Exhausted(plan.input_limit, tuple(parts), kind)

    async def _checkpoint(
        self,
        system: str,
        selected: ModelSelection,
        turn: SideTurn,
        emit: Callable[..., Awaitable[None]],
        *,
        plan: Optional[Budget] = None,
        image_sizes: Optional[Mapping[str, int]] = None,
    ) -> _Outcome:
        """Sections 6 and 7: a checkpoint turn, the side turn ``_checkpoint_turn`` built; on success its row joins
        the context. The events and the run's bound are the checkpoint's; the turn is ``side_turn``'s."""
        reason, mode = turn.detail.reason, turn.detail.mode
        await emit(CompactionStarted, reason=reason)
        result = await self.side_turn(turn, selected, system=system)
        if result.outcome == "failed":
            # A terminal rejection isn't a Stop. Never replay a spent repair (or bypass
            # the length cooldown). A cancelled run or failed commit raises instead.
            if turn.freeze:
                await self._discard_checkpoint()
            self._unproductive += 1
            await emit(CompactionFailed, reason=reason, error=result.error)
            return _Outcome(False, result.overflow)
        row = result.folded
        assert row is not None  # a checkpoint's fold commits its row or fails
        ineffective = False
        if mode == "normal":
            ineffective = row.payload["tokens_after_estimate"] >= INEFFECTIVE_RATIO * row.payload["threshold"]
            if not ineffective and plan is not None and plan.over_image_guardrail:
                after_count, after_bytes = request_image_stats(
                    self._carried(_borrowed_context_view(self._rows)), image_sizes
                )
                ineffective = (
                    (plan.image_count >= MAX_CONTEXT_IMAGES and after_count >= INEFFECTIVE_RATIO * MAX_CONTEXT_IMAGES)
                    or (
                        plan.image_bytes >= MAX_CONTEXT_IMAGE_BYTES
                        and after_bytes >= INEFFECTIVE_RATIO * MAX_CONTEXT_IMAGE_BYTES
                    )
                    or after_count >= MAX_CONTEXT_IMAGES
                    or after_bytes >= MAX_CONTEXT_IMAGE_BYTES
                )
        if ineffective:
            self._unproductive += 1  # it made too little room to count as progress
        await emit(
            CompactionFinished,
            event_id=row.row_id,
            reason=reason,
            mode=mode,
            tokens_before=row.payload["tokens_before"],
            tokens_after_estimate=row.payload["tokens_after_estimate"],
        )
        return _Outcome(True)

    def _roll_size(self, system: str, selected: ModelSelection, turn: SideTurn, view: ContextView) -> int:
        """Our count of the first request of ``turn``, with no usage anchor."""
        return self._side_request(system, selected, turn, view, (), None)[2].est

    def _recent_checkpoint(
        self, system: str, selected: ModelSelection, request: ModelRequest, view: ContextView, plan: Budget, cut: int,
        *, refused_roll: int | None = None,
    ) -> Optional[SideTurn]:
        """Keep at most the recent half. Measure fixed costs first, without an anchor from the omitted prefix."""
        skip = half_cut(view.units, turn_inputs=self._turn_inputs, pinned=view.pinned)
        # Nothing between the omission and the verbatim tail could be summarized.
        if skip is None or skip >= cut:
            return None
        turn = self._checkpoint_turn(request, selected, view, plan, cut, mode="rolling", reason="overflow", skip_units=skip)
        empty = replace(turn, skip_units=len(view.units))
        fixed = self._side_request(system, selected, empty, view, (), None)[2]
        # Select history against the ordinary reserve, not the bonus space an empty view would offer.
        room = fixed.input_limit - turn.max_tokens(selected.capabilities) - fixed.margin - fixed.est
        if refused_roll is not None:
            room = min(room, (refused_roll - fixed.est) // 2)
        # Keep the earliest whole batch that fits, even mid-Turn. Only a response without a
        # preceding checkpoint needs room for a user message before it.
        reserve = message_tokens(_TRIM_NOTICE, extra=fixed.extra)
        start = len(view.units)
        for i in range(len(view.units) - 1, skip - 1, -1):
            unit = view.units[i]
            room -= unit_tokens(unit, extra=fixed.extra)
            if room < 0:
                break
            if view.checkpoint is not None or unit.lead.kind == "input" or room >= reserve:
                start = i
        if start >= cut:
            return None
        return self._checkpoint_turn(request, selected, view, plan, cut, mode="rolling", reason="overflow", skip_units=start)

    def _return_boundary(self) -> str | None:
        return next((row.row_id for row in reversed(self._rows) if row.kind == "context_return"), None)

    async def _discard_checkpoint(self) -> None:
        try:
            await self._scope.call(
                lambda: self.context.checkpoint_store.save_checkpoint_work(self.session_id, None), interruptible=False,
            )
        except (_Aborted, asyncio.CancelledError):
            raise
        except Exception as exc:
            logger.warning("Cannot retire checkpoint: %s", type(exc).__name__)

    async def _pending_checkpoint(
        self, system: str, request: ModelRequest, selected: ModelSelection, view: ContextView, plan: Budget,
    ) -> SideTurn | None:
        """Check once per run under its single writer, before starting any new checkpoint.

        Check the saved *projection* against the live prefix, not a projection ending
        at the old sequence: an edit or late result may have landed since then.
        """
        store = self.context.checkpoint_store
        try:
            data = await self._scope.call(lambda: store.checkpoint_work(self.session_id))
            if data is None:
                return None
            try:
                step = await self._scope.call(lambda: asyncio.to_thread(Step.decode, data, self.session_id))
            except (KeyError, ValueError, TypeError, AttributeError, RecursionError) as exc:
                logger.warning("Invalid checkpoint work: %s", type(exc).__name__)
                await self._discard_checkpoint()
                return None
            base = step.base
            if (not self._stopped and (not self._cooling or step.complete)
                    and base.route == self._length_key(request, selected, view, plan)
                    and base.boundary == self._return_boundary() and base.count <= len(view.units)
                    and base.point <= view.context_seq and base.cut >= view.pinned
                    and view.units[base.count - 1].seq <= base.point):
                await self._prefetch_typed(view)
                if self._typed_failure is not None:
                    # A busy host isn't evidence of an edit. Retry the missing rows once.
                    await self._prefetch_typed(view)
                turn = self._checkpoint_turn(request, selected, view, plan, base.cut, mode=base.mode,
                                             reason=base.reason, skip_units=base.skip, resume=step)
                if turn.refused:
                    return None
                prefix, _ = self._built(system, selected, messages=self._rehydrated())
                stamp = await self._scope.call(lambda: asyncio.to_thread(base.fingerprint, view, turn.prompt, prefix))
                if stamp == step.fingerprint:
                    return turn
            await self._discard_checkpoint()
        except (_Aborted, asyncio.CancelledError):
            raise
        except Exception as exc:
            logger.warning("Cannot resume checkpoint: %s", type(exc).__name__)
        return None

    def _checkpoint_turn(
        self, request: ModelRequest, selected: ModelSelection, view: ContextView, plan: Budget, cut: int,
        *, mode: str, reason: str, skip_units: int = 0, resume: Step | None = None,
    ) -> SideTurn:
        """The checkpoint turn for ``cut`` (C-10 section 12): a whole view, a rolling prefix or a trimmed retry,
        then the checkpoint request, under ``DREAMING``. It starts with the previous mind (the template at a
        first v5 checkpoint) and this cut's memo list in its scratch root (section 6). Its check accepts a final reply
        holding one checkpoint block above the floor of the route it was planned on. Only the block and the mind
        can ask for repair; the fold settles the memo locally and commits the checkpoint row."""
        previous = view.compaction.payload if view.compaction is not None else {}
        # Every empty section of the stored mind holds its placeholder (section 7): one stored before the placeholders,
        # or one whose turn left a section blank, so the section can be filled without a heading in oldText.
        prior: str = with_placeholders(previous.get("mind") or "")
        start = prior or MIND_TEMPLATE
        window = plan.window
        refused = None
        pins = self._turn_inputs | set(resume.base.pins) if resume else self._turn_inputs
        try:
            memo = self._memo_list(view, cut, pins)
        except (_Aborted, asyncio.CancelledError):
            raise
        except Exception as failure:
            # A host that cannot say which inputs a person typed fails the checkpoint before any model call.
            memo = MemoList()
            refused = f"The checkpoint could not be prepared: the host failed: {type(failure).__name__}: {failure}"
        lines = memo.lines()
        listed = "".join(f"{line}\n" for line in lines)  # memo.md as the turn starts
        prompt = checkpoint_request(
            lines,
            mind=prior,
            scratch=os.path.abspath(self.context.scratch_dir) if self.context and self.context.scratch_dir else None,
            window=window,
            trimmed=bool(skip_units),
            speaks_by_send=self._speaks_by_send,
        )

        def check(message: AssistantMessage, files: Files, final: bool) -> Optional[str]:
            problem = checkpoint_block(checkpoint_text(message), plan.window)[1]
            found = [problem] if problem is not None else []
            if final or files is None:
                # With no repair left, only a reply without a checkpoint fails the turn; the files fall back (fold).
                return found[0] if found else None
            found += review_mind(_mind_text(files), start, window).problems()
            return "; ".join(found) or None

        async def fold(reply: SideReply) -> Folded:
            # The side turn folds only a reply its check accepted: the block's text is the now.
            checkpoint = checkpoint_block(checkpoint_text(reply.message), plan.window)[0]
            origin = reply.message.origin
            summarizer = {
                "origin": {"provider": origin.provider, "api": origin.api, "model": origin.model},
                "prompt_version": PROMPT_VERSION,
                "rounds": reply.rounds,
            }
            left = reply.files
            try:
                hosted = await self._hosted(view, cut)
                mind, shown = await self._settled_mind(left, start, prior, window)
                skills = await self._carried_skills(view, cut, plan.window)
            except (_Aborted, asyncio.CancelledError):
                raise
            except Exception as failure:
                # Only the host's part after the model answered (state, lookup, skills, the mind's copy) is a failed
                # checkpoint, counted; an error building the row itself ends the run, like any engine error.
                return Folded(
                    None, f"The checkpoint row could not be built: the host failed: {type(failure).__name__}: {failure}"
                )
            # A memo.md that cannot be read keeps every item: more of the user's words, never fewer (section 10). So
            # does one the turn left as written after its tool budget closed: it may never have had room to check it.
            untouched = left is not None and left.get(MEMO_FILE) == listed
            checked = None if left is None or (reply.closed and untouched) else memo.read(left.get(MEMO_FILE))
            payload, _ = await self._compaction(
                request,
                view,
                plan,
                cut,
                mode=mode,
                reason=reason,
                checkpoint=checkpoint,
                summarizer=summarizer,
                usage=reply.usage,
                turn_inputs=pins,
                hosted=hosted,
                mind=mind,
                mind_shown=shown,
                memo=fit_memo(memo.select(checked), memo_budget(window)),
                skills=skills,
                skipped=skip_units,
            )
            (row,) = await self._commit_context([("compaction", payload)])
            return Folded(row)

        key = self._length_key(request, selected, view, plan)
        freeze = None
        if self.context.checkpoint_store:
            freeze = resume.base if resume else Freeze(
                self.session_id, key, view.context_seq, len(view.units), cut, skip_units,
                tuple(sorted(pins)), mode, reason, self._return_boundary(),
            )
        return SideTurn(
            purpose="checkpoint",
            length_key=key,
            freeze=freeze,
            resume=resume,
            detail=CheckpointDetail(reason=reason, mode=mode),
            units=None if mode == "normal" or skip_units else cut,
            skip_units=skip_units,
            prompt=prompt,
            policy=DREAMING,
            max_tokens=lambda capabilities: checkpoint_max_tokens(capabilities, self.max_tokens),
            fold=fold,
            check=check,
            repair=checkpoint_repair,
            # Each file ends with a newline, as a text file does: an oldText written that way still matches.
            files={MIND_FILE: f"{start}\n", MEMO_FILE: listed},
            refused=refused,
        )

    def _memo_bounds(self, view: ContextView) -> tuple[int, set[int], int]:
        """What a memo may offer (section 7): inputs after ``boundary`` or among ``released`` (the inputs the latest
        checkpoint kept as they were), and the latest checkpoint's ``summarized_to_seq``."""
        row = view.compaction
        previous = row.payload if row is not None else {}
        summarized = previous.get("summarized_to_seq", 0) if row is not None else 0
        boundary = 0 if row is not None and "memo" not in previous else summarized
        return boundary, set(previous.get("kept_inputs", ())), summarized

    async def _prefetch_typed(self, view: ContextView) -> None:
        """Ask the host, off the event loop, which inputs any cut of ``view`` could move out a person typed; a failure
        is kept for the memo to raise (``_typed_by``)."""
        host = self.context.host if self.context is not None else None
        if host is None:
            return
        boundary, released, _ = self._memo_bounds(view)
        last = view.units[-1].seq if view.units else 0
        missing = [
            entry.row_id
            for entry in self._rows
            if entry.kind == "input"
            and (boundary < entry.context_seq <= last or entry.context_seq in released)
            and entry.row_id not in self._typed
            and entry.row_id not in view.omitted
        ]
        if not missing:
            return
        try:
            found = await self._scope.call(lambda: asyncio.to_thread(host.user_messages, missing))
        except (_Aborted, asyncio.CancelledError):
            raise
        except Exception as failure:
            self._typed_failure = failure
            return
        self._typed_failure = None
        for row_id in missing:
            value = found.get(row_id)
            self._typed[row_id] = value if isinstance(value, str) else None

    def _memo_list(self, view: ContextView, cut: int, pins: set[int] | None = None) -> MemoList:
        """memo.md for a checkpoint at ``cut`` (C-9 section 7): what the previous checkpoint's memo carries, checked,
        then every input a person typed that this cut takes out of the context and no memo offered before,
        unchecked. The in-flight Turn's inputs the cut keeps are not offered: they stay as they were. A
        ``checkpoint-v4`` row has no memo, so the inputs it summarized are offered too, previewed longer: the
        conversation the turn reads no longer shows them."""
        previous = view.compaction.payload if view.compaction is not None else {}
        carried = tuple(MemoItem(**item) for item in previous.get("memo", ()))
        boundary, released, summarized = self._memo_bounds(view)
        through = summarized_to_seq(view, cut)
        pins = self._turn_inputs if pins is None else pins
        kept = {unit.seq for unit in view.units[:cut] if unit.lead.kind == "input" and unit.seq in pins}
        known = {item.seq for item in carried}
        offered = [
            entry
            for entry in self._rows
            if entry.kind == "input"
            and (boundary < entry.context_seq <= through or entry.context_seq in released)
            and entry.context_seq not in kept
            and entry.context_seq not in known
            and entry.row_id not in view.omitted
        ]
        typed = self._typed_by(offered)
        new = tuple(memo_item(entry.context_seq, typed[entry.row_id]) for entry in offered if entry.row_id in typed)
        hidden = frozenset(item.seq for item in new if item.seq <= summarized and item.seq not in released)
        return MemoList(tuple(sorted((*carried, *new), key=lambda item: item.seq)), frozenset(known), hidden)

    def _typed_by(self, entries: Sequence[ContextEntry]) -> dict[str, str]:
        """What a person typed for each of ``entries`` that is a person's message, by row id, from the host's answers
        the stage prefetched (``_prefetch_typed``); its failure is raised here."""
        host = self.context.host if self.context is not None else None
        if host is None:
            return {}
        if any(entry.row_id not in self._typed for entry in entries):
            if self._typed_failure is not None:
                raise self._typed_failure
            raise RuntimeError("the memo asked for inputs the stage did not prefetch")
        return {entry.row_id: typed for entry in entries if (typed := self._typed.get(entry.row_id)) is not None}

    async def _settled_mind(self, files: Files, start: str, prior: str, window: int) -> tuple[str, str]:
        """The mind a checkpoint keeps, and what it shows of it (section 10), from the mind.md the turn left: with
        its structure lost, or past ``MIND_REVERT``, the previous mind; still the template, none; past a section's
        limit, the whole kept and the section shown cut to it, pointing to a read-only copy of the whole. With no
        scratch root, the mind could not be revised: the previous one stays."""
        if files is None:
            return prior, await self._kept_mind(prior, window)
        left = _mind_text(files)
        review = review_mind(left, start, window)
        if left is None or review.structure is not None or review.tokens > mind_revert(window):
            return prior, await self._kept_mind(prior, window)
        if review.empty:
            return "", ""
        if not review.needs_cut:
            return left, left
        marker = await self._mind_copy(left)
        return left, fit_mind(left, marker, window)[0]

    async def _kept_mind(self, mind: str, window: int) -> str:
        """What a checkpoint shows of the previous mind it keeps; its copy is written when this route cuts it."""
        shown = self._mind_shown(mind, window)
        if shown != mind:
            await self._mind_copy(mind)
        return shown

    def _mind_shown(self, mind: str, window: int) -> str:
        """What a checkpoint shows of a kept mind on a route of ``window`` tokens, fitted to that route.
        A mind kept whole on a large route is cut here on a small one; its copy was written when it was first cut,
        or is written now (``_mind_copy`` is called by the fold; a drop only points)."""
        if not mind or not review_mind(mind, mind, window).needs_cut:
            return mind
        return fit_mind(mind, self._mind_marker(mind), window)[0]

    def _mind_path(self, mind: str) -> Optional[str]:
        """Where the read-only copy of ``mind`` is, named by the SHA-256 of its text; None without ``checkpoint_dir``."""
        directory = self.context.checkpoint_dir if self.context is not None else None
        if directory is None:
            return None
        digest = hashlib.sha256(mind.encode("utf-8", "surrogatepass")).hexdigest()[:16]
        return os.path.join(directory, f"mind-{digest}.md")

    def _mind_marker(self, mind: str) -> str:
        """The note a cut mind section ends with: where the read-only copy of the whole mind is (section 10)."""
        path = self._mind_path(mind)
        return MIND_CUT_UNSTORED if path is None else MIND_CUT.format(path=path)

    async def _mind_copy(self, mind: str) -> str:
        """Write the read-only copy of ``mind`` a cut section points to, once per content; its marker."""
        path = self._mind_path(mind)
        if path is None:
            return MIND_CUT_UNSTORED

        def write() -> None:
            if os.path.isfile(path):
                return  # the same content, by its name: it is published only whole
            directory = os.path.dirname(path)
            os.makedirs(directory, exist_ok=True)
            # Whole or not at all: a private temporary file, synced, then renamed onto the name.
            tmp = os.path.join(directory, f".mind-{secrets.token_hex(6)}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o444)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(mind.encode("utf-8", "surrogatepass"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, path)
            except BaseException:
                with suppress(OSError):
                    os.unlink(tmp)
                raise

        await self._scope.call(lambda: asyncio.to_thread(write), interruptible=False)
        return MIND_CUT.format(path=path)

    async def _carried_skills(
        self, view: ContextView, cut: int, window: int, *, previous_only: bool = False
    ) -> tuple[CarriedSkill, ...]:
        """The skills a checkpoint at ``cut`` carries back (section 7), rendered by the host as they read now: every
        candidate in one call, off the event loop (resolving skills reads the filesystem)."""
        host = self.context.host if self.context is not None else None
        if host is None:
            return ()
        candidates = skill_candidates(view, cut)
        if previous_only:
            # A mechanical drop must not add new bodies at the expense of the previous mind and memo.
            previous = view.compaction.payload if view.compaction is not None else {}
            prior = {skill["name"] for skill in previous.get("skills_carried", previous.get("skills", ()))}
            candidates = [pair for pair in candidates if pair[0] in prior]
        if not candidates:
            return ()
        names = [name for name, _ in candidates]
        from core.folder_health import FolderTimeout, read_folder

        session_id, cwd = self.session_id, self.cwd or None
        try:
            rendered = await self._scope.call(lambda: read_folder(
                cwd or ".", lambda: host.skill_contents(session_id, names, cwd=cwd),
            ))
        except FolderTimeout:
            return ()
        return carry_skills(candidates, rendered.get, window)

    # --- C-10 side turn (agent-core-contracts/fork.md section 7) ----------------

    def side_turn_fits(self, turn: SideTurn, route: ModelSelection, *, system: str) -> bool:
        """A dry compose of the first request ``turn`` would send on ``route``, budgeted: a choice, not admission."""
        view = _borrowed_context_view(self._rows)
        plan = self._side_request(system, route, turn, view, (), borrowed_last_anchor(self._rows, view))[2]
        return plan.can_start_checkpoint

    async def side_turn(self, turn: SideTurn, route: ModelSelection, *, system: str) -> SideTurnResult:
        """``turn`` inside the caller's run, first on ``route``, with the run's ``system`` (section 7).

        It goes through the run's model call, silently, and its calls through ``_side_tool``. A response that stops
        with ``stop`` and calls no tool is its reply, which ``turn.fold`` folds into the context; anything else fails
        it. A reply ``turn.check`` rejects gets one corrective follow-up, ``turn.repair``, in this turn; a second
        rejected reply fails it. One ``fork_turn`` audit on every exit but an abort (F7). v1 runs it only while a run
        is active, the Session's one writer; a side turn while idle is reserved.
        """
        view = _borrowed_context_view(self._rows)
        saved = turn.resume
        prefix = self._built(system, route, messages=self._rehydrated())[0] if turn.freeze and not saved else None
        if saved:
            view = replace(view, units=view.units[:saved.base.count], context_seq=saved.base.point)
        anchor = borrowed_last_anchor(self._rows, view)
        point = {"as_of": view.context_seq, "units": turn.units}
        policy = turn.policy
        scratch_dir = self.context.scratch_dir if self.context is not None else None
        gate = PolicyGate(policy, cwd=self.cwd, scratch_dir=scratch_dir)
        # The most a call that does not run adds: one of the policy's two fixed texts (never cut).
        fixed = max(text_tokens(policy.denied), text_tokens(policy.budget_used))
        so_far: list[Message] = []  # what the turn's next request carries after its prompt
        produced: list[Message] = []  # the audit: every attempt's message from the ledger, and the tool results
        start = mark = len(self._attempts)
        measured: list[Budget] = []  # the budget of the turn's latest request, as sent
        rounds = 0
        error: Optional[str] = None
        overflow = False
        reply: Optional[SideReply] = None
        repaired: Optional[str] = None  # the problem the one corrective follow-up named
        closed = False  # a call the turn made got the used-up budget's text instead of running
        selection: Optional[ModelSelection] = route

        follow_up_output = 0
        can_lower = False
        can_grow = False
        length_stop = False

        async def compose(selected: ModelSelection) -> tuple[ModelRequest, dict[str, Tool], int | None]:
            nonlocal follow_up_output, can_lower, can_grow
            request, tools, plan = self._side_request(system, selected, turn, view, so_far, anchor)
            follow_up_output = self._follow_up_output(turn, selected)
            if turn.length_key:
                can_lower = not so_far and _lower_effort(request, selected) is not None
                can_grow = (selected.capabilities.max_output_tokens is None
                            and checkpoint_output_limit(selected.capabilities, self.max_tokens) > plan.output)
            if not (plan.can_fit if so_far else plan.can_start_checkpoint):
                raise _SideTurnTooLarge()
            measured[:] = [plan]
            messages = await self._scope.call(lambda: read_in_worker(clone_messages, request.messages))
            return replace(request, messages=messages), tools, None

        finished: dict[str, Any] = {"outcome": "failed", "error": None, "folded_event_id": None}
        aborted = False
        seeded = False

        async def files() -> Files:
            if not seeded:
                return None
            # Off the event loop, joined like any scratch call: the root closes only after it is done.
            return await self._scope.call(lambda: to_thread_joined(gate.read, list(turn.files)), interruptible=False)

        # Prior calls have already been metered, including orphaned receipts after a Stop.
        # Restore the private request suffix, not the previous run's attempt ledger.
        stamp = saved.fingerprint if saved else None
        if saved:
            so_far.extend(saved.messages)
            rounds, repaired, closed = saved.rounds, saved.repair, saved.closed
            gate.open = not closed
            gate.written.update(saved.files or {})
            if repaired is not None:
                finished["repair"] = repaired

        def total_usage() -> Usage | None:
            return add_usage(saved.usage if saved else None, self._turn_usage(start))

        async def save_step(*, checked: Files = None, complete: bool = False) -> None:
            if not turn.freeze:
                return

            def encode():
                nonlocal stamp
                if not stamp:
                    stamp = turn.freeze.fingerprint(view, turn.prompt, prefix)
                names = gate.written | set(turn.files) if seeded else gate.written
                scratch = gate.read(sorted(names)) if names else None
                if scratch and checked:
                    scratch.update(checked)  # publish precisely the mind and memo the validator read
                if scratch and None in scratch.values():
                    raise ValueError("incomplete checkpoint scratch")
                return Step(turn.freeze, stamp, tuple(so_far), rounds, repaired, closed, scratch, total_usage(), complete,
                            refusal_recovery=recovering, recovery_spent=changed_results).encode()

            try:
                data = await self._scope.call(lambda: to_thread_joined(encode), interruptible=False)
                await self._scope.call(
                    lambda: self.context.checkpoint_store.save_checkpoint_work(self.session_id, data), interruptible=False,
                )
                if gate.written:
                    await self._scope.call(lambda: to_thread_joined(gate.publish_step), interruptible=False)
            except (_Aborted, asyncio.CancelledError):
                raise
            except Exception as exc:
                # Persistence is optional. A failed save cannot lose the synchronous checkpoint.
                logger.warning("Cannot save checkpoint step: %s", type(exc).__name__)

        # Only a fresh, full checkpoint halts on the chat's actual prefix. A resumed or rolling turn
        # always starts a private thread from scratch, even if its text happens to match an older parent.
        checkpoint = message_threads.CheckpointThread(
            first_parent_of=self.session_id if saved is None and turn.units is None and not turn.skip_units else None
        )
        try:
            try:
                seeds = saved.files if saved else turn.files
                if seeds and turn.refused is None and not (saved and saved.complete):
                    # The purpose's files, written before the first call; read back whenever a reply is checked
                    # (C-9 section 6). Their writes are fsynced: never on the event loop.
                    seeded = await self._scope.call(
                        lambda: to_thread_joined(gate.seed, seeds), interruptible=False
                    )
                if turn.freeze:
                    gate.stage_writes()
                if saved and saved.complete:
                    reply = SideReply(so_far[-1], rounds, saved.usage, saved.files, closed)
                elif saved and seeds and not seeded:
                    raise _ResumeUnavailable("cannot restore checkpoint scratch")
                recovering = bool(saved and saved.refusal_recovery)
                changed_results = recovering or bool(saved and saved.recovery_spent)
                while turn.refused is None and reply is None and error is None:
                    # A checkpoint owns only its private suffix. Never indict its
                    # conversation prefix, the memo, or an earlier answered step.
                    fresh_results = (turn.purpose == "checkpoint" and not changed_results and bool(so_far)
                                     and isinstance(so_far[-1], ToolResultMessage))
                    try:
                        async with self._model(
                            system, _silent, selection, compose=compose, purpose="side_turn",
                            checkpoint=checkpoint, after=(turn.prompt, *so_far),
                            checkpoint_results=fresh_results, recovering=recovering,
                        ) as (terminal, tools):
                            selection = None
                    except _SideTurnTooLarge:
                        overflow = True
                        error = f"overflow: the {turn.purpose} request does not fit the model's input limit."
                        break
                    except ProviderProtocolViolation as violation:
                        # Not admitted: a failed side turn, and none of its calls runs.
                        error = str(violation)
                        break
                    finally:
                        produced.extend(item.message for item in self._attempts[mark:] if item.message is not None)
                        mark = len(self._attempts)
                    if isinstance(terminal, ProviderError):
                        if turn.freeze and self.context.service_stopping():
                            # Gateway teardown can win the race against cancellation. Keep the
                            # open Turn and its step; never run overflow relief during shutdown.
                            raise _Aborted()
                        overflow = terminal.kind == "overflow"
                        error = f"{terminal.kind}: {terminal.message}"
                        break
                    message = terminal.message
                    self._scope.check()
                    recovering = False
                    if fresh_results and self._attempts[-1].confirmed_refusal:
                        for index in reversed(range(len(so_far))):
                            result = so_far[index]
                            if not isinstance(result, ToolResultMessage):
                                break
                            so_far[index] = result.with_projected_content((text(refusal_memory.RESULT),))
                        # No calls are run a second time. The audit retains the
                        # original batch; the next step resumes with the markers.
                        recovering = changed_results = True
                        await save_step()
                        continue
                    so_far.append(message)
                    if message.stop_reason == "stop" and not message.tool_calls:
                        left = await files()
                        final = repaired is not None or turn.repair is None
                        problem = turn.check(message, left, final) if turn.check is not None else None
                        if problem is None:
                            reply = SideReply(message, rounds, total_usage(), left, closed)
                            await save_step(checked=left, complete=True)
                            break
                        # The stored audit leaves ``messages`` out. Without the beginning of what was refused nobody could say why
                        # GPT had given 7 tokens in place of its memory (2026-12-31), nor see it where the follow-up healed it.
                        refused = checkpoint_text(message)
                        finished.setdefault("refused", []).append({"text": refused[:300], "characters": len(refused)})
                        if repaired is not None or turn.repair is None:
                            # Its text stays in the audit only; the caller's context is untouched.
                            error = f"The {turn.purpose} turn's reply is not a {turn.purpose}: {problem}."
                            break
                        # One corrective follow-up, inside this turn's own budget, policy, and admission.
                        repaired = problem
                        finished["repair"] = problem
                        follow_up = turn.repair(problem)
                        so_far.append(follow_up)
                        produced.append(follow_up)
                        await save_step(checked=left)
                        continue
                    if message.stop_reason != "tool_use" or not message.tool_calls:
                        # Only a stop with no call is a reply, and only a tool-use stop carries calls. The provider's
                        # word on why it stopped (a refusal's category, say) is the audit's to keep.
                        if message.stop_reason == "length" and turn.length_key:
                            length_stop = True
                            # Some providers also report a full window as length. A known short
                            # response does not justify either an output probe or an effort retry.
                            if message.usage and message.usage.output_tokens < measured[0].output:
                                can_lower = can_grow = False
                        why = f" ({message.error_message})" if message.error_message else ""
                        error = (
                            f"The {turn.purpose} turn stopped with {message.stop_reason}{why}"
                            f" and no usable {turn.purpose}."
                        )
                        break
                    if not gate.open:
                        # Its earlier calls were already answered with the policy's budget text.
                        error = f"The {turn.purpose} turn kept calling tools after its tool budget was used up."
                        break
                    rounds += 1
                    sent = measured[0]
                    grown = sent.est + message_tokens(message, extra=sent.extra)
                    calls = message.tool_calls
                    for index, call in enumerate(calls):
                        self._scope.check()
                        # The bound is the window of the turn's route: a tool runs only while the next request can
                        # still grow by the floor, after the fixed-text results every later call of the batch may
                        # need are reserved (C-9 section 6).
                        reserved = (len(calls) - index - 1) * fixed
                        # The response itself is in grown. Reserve the next request's cap, not the
                        # first request's enlarged cap a second time.
                        room = sent.input_limit - grown - follow_up_output - reserved
                        # A scratch write or edit answers with one short line: it runs above its own floor, uncut.
                        scratch = policy.scratch_floor > 0 and gate.scratch_call(call)
                        floor = policy.scratch_floor if scratch else policy.room_floor
                        gate.open = gate.open and rounds <= policy.max_rounds and room >= floor
                        closed = closed or not gate.open
                        limit = room if scratch else room - policy.room_slack
                        result = await self._side_tool(call, tools, gate, limit=limit, extra=sent.extra)
                        so_far.append(result)
                        produced.append(result)
                        grown += message_tokens(result, extra=sent.extra)
                    await save_step()
            finally:
                if turn.freeze:
                    await to_thread_joined(gate.close)  # may have staged files to remove after an abort
                else:
                    gate.close()
            if turn.refused is not None:
                error = turn.refused
            folded = None
            if reply is not None:
                try:
                    outcome = await turn.fold(reply)
                except (_Aborted, asyncio.CancelledError):
                    raise
                except Exception as exc:
                    # The first commit failure leaves a complete step to retry. If replay
                    # itself fails (e.g. unpublishable text), never wedge every later Turn.
                    # Its key's continued presence proves publication did not commit.
                    if not saved or not saved.complete or self.context.service_stopping():
                        raise
                    raw = await self._scope.call(lambda: self.context.checkpoint_store.checkpoint_work(self.session_id))
                    if raw is None:
                        raise
                    raise _ResumeUnavailable("cannot publish saved checkpoint") from exc
                folded, error = outcome.row, outcome.error
            if reply is None or error is not None:
                finished["error"] = error
                return SideTurnResult("failed", None, error, overflow)
            finished.update(outcome="completed", folded_event_id=folded.row_id if folded is not None else None)
            return SideTurnResult("completed", folded, None)
        except (_Aborted, asyncio.CancelledError, _ResumeUnavailable):
            # A cancelled run admits no audit; an unavailable resume spent no attempt or probe.
            aborted = True
            raise
        except BaseException as failure:
            if finished["outcome"] != "completed" and finished["error"] is None:
                finished["error"] = f"{type(failure).__name__}: {failure}"  # a failed fold, or a failed compose
            raise
        finally:
            message_threads.forget_checkpoint(checkpoint)
            if not aborted:
                if turn.length_key:
                    if finished["outcome"] == "completed":
                        self._checkpoint_lengths = None
                    elif length_stop or (self._checkpoint_lengths and not self._cooling):
                        # Consume either retry once, even if it fails for a different reason.
                        action = "cool"
                        if not self._checkpoint_lengths:
                            if can_grow:
                                action = "grow"
                            elif can_lower:
                                action = "lower"
                        self._checkpoint_lengths = {"key": turn.length_key, "action": action, "at": self.context.clock()}
                    if self._checkpoint_lengths:
                        finished["checkpoint_lengths"] = self._checkpoint_lengths
                await self._audit("fork_turn", self._side_record(turn, point, rounds, produced, start, finished))
                for attempt in self._attempts[start:]:
                    self._unsettled_wire_facts.pop(id(attempt.cache), None)

    def _checkpoint_limit(self, turn: SideTurn, route: ModelSelection) -> int:
        # An undeclared limit can hide a hard 8K ceiling. Probe above it only on an optional
        # length retry, never during mandatory relief where a 400 could force a drop.
        if turn.detail.reason == "threshold" and self._length_action == "grow":
            return checkpoint_output_limit(route.capabilities, self.max_tokens)
        return output_tokens(route.capabilities, self.max_tokens)

    def _follow_up_output(self, turn: SideTurn, route: ModelSelection) -> int:
        if not turn.length_key:
            return turn.max_tokens(route.capabilities)
        return min(CHECKPOINT_MAX_TOKENS, self._checkpoint_limit(turn, route))

    def _side_request(
        self,
        system: str,
        route: ModelSelection,
        turn: SideTurn,
        view: ContextView,
        so_far: Sequence[Message],
        anchor: Optional[Anchor],
    ) -> tuple[ModelRequest, dict[str, Tool], Budget]:
        """A side turn's request on ``route`` and its budget (section 7 step 1): after the caller's rehydrated
        messages, its view through the turn's units, the turn's prompt, and the turn so far. The dry run and the
        turn itself compose it here, so they cannot differ."""
        if turn.skip_units:
            view = replace(view, units=view.units[turn.skip_units:], pinned=0)
            anchor = None
        base = view.prefix(len(view.units) if turn.units is None else turn.units)
        if turn.skip_units and base and not isinstance(base[0], UserMessage):
            base = (_TRIM_NOTICE, *base)
        transcript = (*base, turn.prompt, *so_far)
        request, tools = self._built(
            system, route, messages=(*self._rehydrated(), *transcript), max_tokens=turn.max_tokens(route.capabilities)
        )
        if turn.length_key and self._length_action == "lower":
            lower = _lower_effort(request, route)
            if lower:
                request = replace(request, reasoning_effort=lower)
        plan = budget(request, route.capabilities, transcript=transcript, anchor=anchor)
        if turn.length_key:
            # Only grow: a view that fails admission still takes the overflow ladder. On an unknown
            # hop a tool follow-up may also need room for the final block beyond the 8K default.
            follow_up = self._follow_up_output(turn, route)
            if so_far:
                output = min(follow_up, plan.input_limit - plan.est)
            else:
                limit = self._checkpoint_limit(turn, route)
                output = min(limit, plan.checkpoint_output_room - follow_up)
            if output > plan.output:
                request = replace(request, max_tokens=output)
                plan = replace(plan, output=output)
        return request, tools, plan

    def _turn_usage(self, start: int) -> Optional[Usage]:
        """The usage every attempt of a side turn reported, from the ledger."""
        usage = None
        for item in self._attempts[start:]:
            usage = add_usage(usage, item.message.usage if item.message is not None else None)
        return usage

    def _side_record(
        self,
        turn: SideTurn,
        point: Mapping[str, Any],
        rounds: int,
        produced: Sequence[Message],
        start: int,
        finished: Mapping[str, Any],
    ) -> dict[str, Any]:
        """A side turn's audit (``ForkTurn``, section 15): its purpose, policy, point, detail, messages, usage, and
        outcome."""
        messages = []
        for message in produced:
            try:
                messages.append(message_to_dict(message))
            except (ValueError, RecursionError) as invalid:
                # Arguments a provider sent that are not JSON: refused at admission (the turn's error names
                # them), and no JSON row can hold them either.
                self._outcome.diagnostic(type(invalid).__name__, f"Side turn audit left out a message: {invalid}")
        record: dict[str, Any] = {
            "version": 1,
            "purpose": turn.purpose,
            "policy": turn.policy.name,
            "point": dict(point),
            "detail": asdict(turn.detail),
            "rounds": rounds,
            "messages": messages,
        }
        usage = self._turn_usage(start)
        if usage is not None:
            record["usage"] = usage_to_dict(usage)
        cache_attempts = [
            {"cache": item.cache, **({"usage": usage_to_dict(item.message.usage)} if item.message and item.message.usage else {})}
            for item in self._attempts[start:] if item.cache is not None
        ]
        if cache_attempts:
            record["cache_attempts"] = cache_attempts
            record["cache_state"] = list(self._cache_tracker.latest.values())
        return {**record, **finished}

    async def _side_tool(
        self, original: ToolCallBlock, tools: Mapping[str, Tool], gate: PolicyGate, *, limit: int, extra: float
    ) -> ToolResultMessage:
        """The side turn's tool pipeline (section 7 step 3); nothing it produces is committed.

        The budget first, then the policy, then execution (a scratch write or edit through the root's
        descriptor), then the bound on whatever result came out. No user hook runs in a side turn (v1).
        """
        call = deepcopy(original)
        decision = gate.decide(call) if gate.open else Decision(denial=gate.policy.budget_used)
        if decision.denial is not None:
            # The policy's fixed texts are short and never cut: a truncation note would invite another call.
            return ToolResultMessage(call.id, call.name, (text(decision.denial),), True)
        if decision.scratch is not None:
            # Relative to the scratch root's descriptor: no pathname is resolved again. Joined, never interrupted:
            # the worker thread outlives a cancelled await, and the root closes only after it is done (C-9 section 6).
            result = await self._scope.call(
                lambda: to_thread_joined(gate.run, call, decision.scratch), interruptible=False
            )
        elif (tool := tools.get(call.name)) is None:
            result = ToolResult((text(f"Tool {call.name} is not available."),), is_error=True)
        else:
            # A side turn's call has no committed response, so no instance: it starts no job (F4).
            gate.read_own_write(call)
            result = await self._execute(tool, call, None, _silent)
        # Every other result that enters the turn is bounded to the room the window leaves (C-9 section 6).
        message = ToolResultMessage(call.id, call.name, result.content, result.is_error, hosted=result.hosted)
        return message.with_projected_content(fit_result(message.content, limit, extra=extra))

    async def _drop(
        self,
        request: ModelRequest,
        view: ContextView,
        plan: Budget,
        cut: int,
        emit: Callable[..., Awaitable[None]],
        *,
        carry: bool,
        smaller_than: int | None,
        pending: _Ladder | None,
    ) -> bool:
        """Section 8 (c): the earliest part moves out with no model call; the previous checkpoint stays when it can
        fit (``_carries``). A terminal drop is published only if it saves space, including any partial just written.
        """
        if smaller_than is None and pending is None:
            await emit(CompactionStarted, reason="overflow")
        hosted = await self._hosted(view, cut)
        try:
            dropped = await self._dropped(view, cut, carry=carry, window=plan.window)
            if dropped.get("mind_shown", "") != dropped.get("mind", ""):
                await self._mind_copy(dropped["mind"])  # this route cuts the mind the drop carries: its copy must exist
        except (_Aborted, asyncio.CancelledError):
            raise
        except Exception:
            if not carry:
                raise
            # What it would carry cannot be gathered (the host, the mind's copy): the drop must still free the room.
            logger.warning("Cannot gather what a drop would carry; dropping without it", exc_info=True)
            dropped = await self._dropped(view, cut, carry=False, window=plan.window)
        payload, after = await self._compaction(request, view, plan, cut, **dropped, hosted=hosted)
        if pending is not None:
            if pending.drop is not None:
                # It takes the place of the provisional cut, whose own row is never written.
                payload = {**payload, "previous_compaction_id": pending.drop["previous_compaction_id"]}
            pending.drop = payload
            return True
        if smaller_than is not None:
            if messages_tokens(after.messages, extra=plan.extra) >= smaller_than:
                return False
            await emit(CompactionStarted, reason="overflow")
        (row,) = await self._commit_context([("compaction", payload)])
        await self._drop_finished(row, emit)
        return True

    @staticmethod
    async def _drop_finished(row: ContextEntry, emit: Callable[..., Awaitable[None]]) -> None:
        await emit(
            CompactionFinished,
            event_id=row.row_id,
            reason="overflow",
            mode="dropped",
            tokens_before=row.payload["tokens_before"],
            tokens_after_estimate=row.payload["tokens_after_estimate"],
        )

    async def _compaction(
        self,
        request: ModelRequest,
        view: ContextView,
        plan: Budget,
        cut: int,
        *,
        mode: str,
        reason: str,
        checkpoint: str,
        summarizer: Optional[Mapping[str, Any]],
        usage: Optional[Usage],
        hosted: tuple[tuple[str, ...], Optional[str]],
        checkpoint_omitted: bool = False,
        mind: str = "",
        mind_shown: Optional[str] = None,
        memo: Sequence[MemoItem] = (),
        turn_inputs: set[int] | None = None,
        skills: Sequence[CarriedSkill] = (),
        skipped: int = 0,
    ) -> tuple[dict[str, Any], ContextView]:
        """The checkpoint row for ``cut`` (section 7), uncommitted, and the context it would leave.

        The one builder of a ``Compaction`` row: the drop, the checkpoint turn, and the stop check's dry run.
        ``hosted`` is the host's part (``_hosted``).
        """
        state, earlier = hosted
        payload = compaction_payload(
            view,
            cut,
            mode=mode,
            reason=reason,
            checkpoint=checkpoint,
            state=state,
            earlier_record=earlier,
            tokens_before=plan.est,
            threshold=plan.threshold,
            window=plan.window,
            summarizer=summarizer,
            usage=usage,
            checkpoint_omitted=checkpoint_omitted,
            turn_inputs=self._turn_inputs if turn_inputs is None else turn_inputs,
            mind=mind,
            mind_shown=mind_shown,
            memo=memo,
            skills=skills,
            skipped=skipped,
        )
        seq = max((row.context_seq for row in self._rows), default=0) + 1
        if self._carry_projection:
            payload["carry_projection"] = self._carry_projection
        candidate = ContextEntry(self.session_id, seq, "compaction", "uncommitted-compaction", payload=payload)
        after = _borrowed_context_view([*self._rows, candidate])
        # What the next request would carry; it is budgeted for real when it is built.
        payload["tokens_after_estimate"] = request_tokens(
            request.system, request.tools, self._carried(after), native_hosted_tools(request), extra=plan.extra
        )
        return payload, after

    async def _hosted(self, view: ContextView, cut: int) -> tuple[tuple[str, ...], Optional[str]]:
        """The host's part of a checkpoint row for ``cut``: the rendered ``state`` and the earlier-record lookup."""
        host = self.context.host
        if host is None:
            return (), None
        needed = StateRequest(self.session_id)
        state = tuple(await self._scope.call(lambda: host.render_state(needed)))
        if not all(isinstance(item, str) for item in state):
            raise TypeError("ContextHost.render_state must return strings")
        return state, host.earlier_record(self.session_id, summarized_to_seq(view, cut))

    async def _commit_context(
        self, rows: Sequence[tuple[Literal["compaction", "context_edit"], Mapping[str, Any]]]
    ) -> tuple[ContextEntry, ...]:
        """The one writer of C-9 state (invariant 3).

        Edits or a checkpoint, with the hook state of this commit point, go in one transaction, before any event
        announces the transition. A failed commit changes nothing, in memory or on disk.
        """
        entries: list[tuple[str, Mapping[str, Any]]] = []
        representation = state_representation(self._ctx.state)
        state = deepcopy(self._ctx.state)
        if representation != self._committed_state_json:
            entries.append(("agent_state", {"version": 1, "state": state}))
        entries.extend(rows)
        committed = await self._scope.call(
            lambda: self.store.append_payloads(self.session_id, deepcopy(entries)), interruptible=False
        )
        self._rows.extend(committed)
        self._committed_state, self._committed_state_json = state, representation
        return tuple(row for row in committed if row.kind != "agent_state")

    async def _audit(self, kind: Literal["fork_turn", "attempt"], payload: Mapping[str, Any]) -> None:
        """A non-context audit row; never context, so losing it never fails the run."""
        try:
            await self._scope.call(
                lambda: self.store.append_audit(self.session_id, kind, deepcopy(dict(payload))),
                interruptible=False,
            )
        except _Aborted:
            raise
        except Exception as error:
            self._outcome.diagnostic(type(error).__name__, f"Audit write failed ({kind}): {error}")
