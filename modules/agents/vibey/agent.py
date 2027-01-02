"""``VibeyAgent``: the Avibe Agent engine (``core.agent_core``) as the ``vibey`` backend.

One Turn is one ``Agent.run`` (plan section 4). The adapter

* resolves the model through Model Hub (``resolve_hop``) before the input is
  written, so a refused route fails like any backend that never started;
* marks native acceptance, which materializes the input's ``messages`` row, and
  then runs the loop, whose rows *are* the transcript (C-5);
* delivers every committed response through the same emit path as the other
  backends; the dispatcher writes the committed row's display columns instead
  of persisting a second row (``MessageOutput.persisted_row_id``);
* steers the running loop with P1 deliveries and lets a refused steer fall back
  to the P3 queue; Stop aborts the run;
* runs every Turn with C-9 context management (``VibeyContextHost``), within
  the route's Model Hub limits;
* before any run of a Session in this process, under the Session writer lock,
  settles open tool calls (T2) and admits accepted inputs that were never
  consumed (T3); at startup it settles every Session's open calls eagerly,
  except a running command of a Turn not yet settled. The Turn owner then
  reruns the Turn a restart interrupted in place, as a transcript resume of
  itself (T4; ``vibey`` is a process-bound runtime), whose T2 waits for that
  command as its live call would, or settles the Turn after having it handed to
  a Watch; a run the service stop cut leaves its Turn open for that.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import time
import traceback
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Mapping, Optional, Sequence

import httpx
from sqlalchemy import and_, literal_column, or_, select, text as sql_text, union
from sqlalchemy.engine import Engine

from config import paths
from core.agent_core.agent.events import (
    NAMED_ERROR_KINDS,
    AgentError,
    AgentEvent,
    CompactionFailed,
    CompactionFinished,
    InputsSent,
    MessageCommitted,
    RunEnded,
    ToolFinished,
    ToolStarted,
)
from core.agent_core.agent.hooks import AgentInput
from core.agent_core.agent.lifecycle import RunAborted
from core.agent_core.agent.loop import Agent
from core.agent_core.agent.preview import RequestPreview
from core.agent_core.agent.models import ModelSelection, RetryPolicy
from core.agent_core.agent.recovery import settle_open_calls
from core.agent_core.harness.context import ContextConfig, cache_cold
from core.agent_core.ai.provider import ModelRequest
from core.agent_core.harness.projection import open_tool_calls
from core.agent_core.hosted_continuations import pending_hosted
from core.agent_core.ai.request_artifacts import RequestArtifactStore, capture_model_requests
from core.agent_core.ai.transform import in_flight_position
from core.agent_core.tools.base import CallInstance, ToolResult
from core.agent_core.tools.paths import to_thread_joined
from core.agent_core.tools.jobs import PrunePass, call_instance
from core.agent_core.messages import (
    HOSTED_RENDER_EPOCH,
    HOSTED_RENDER_RULE,
    HOSTED_RESULT_TOOLS,
    IMAGE_MIME_TYPES,
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
    has_reply,
    message_from_dict,
    text as text_block,
)
from core.agent_input import AgentInputMetadata, recovered_steer_text
from core.agent_session_context import session_model_settings, session_speed_for_context
from core.services.agent_steering import (
    ActiveSteerTarget,
    SteerOutcome,
    SteerReconcileRequest,
    SteerRequest,
    SteerResult,
    result as steer_result,
)
from core.backend_failure import emit_backend_failure, harness_failure_origin_run_id
from core.agent_output import Narration, Notice, Reply, ToolActivity, TurnEnd, TurnOutcome, emit_output
from storage.agent_session_rows import is_bot_session, reserve_write_lock
from core.bots import bot_handle_for_session_id
from core.im_reply import has_bound_room
from core.citations import CitationBundle, materialize_citations, register_citations, register_text_citations
from core.delivery_target import routed_delivery_context
from core.hosted_activity import HostedActivity, hosted_line, native_activities, proxy_activity
from core.message_output import MessageOutput, terminal_output_for
from core.tool_activity import PROJECTION_KEY, PROJECTION_VERSION, SOURCE_KEY, relative_to as _relative_to, source_link
from core.native_dispatch_phase import (
    mark_backend_dispatch_attempted, mark_prewrite_input_retired, mark_prewrite_recovery_required,
)
from core.seen import inputs_went_out
from core.processing_indicator import STOPPED_REACTION_EMOJI
from core.message_dispatcher import turn_owes_direct_reply
from core.reply_enhancer import process_reply, strip_cut_controls, strip_silent_blocks
from core.skill_observability import accept_catalog
from modules.agents.vibey.context import (
    VibeyContextHost,
    budgeted,
    mark_skill_loads,
)
from modules.agents.vibey.errors import RESET_HELPS, error_key, error_text, refusal_notice_text, sender_text
from core.folder_health import FolderFlushing, FolderTimeout, read_folder
from core.prompt_registry import RenderedPromptBlock
from modules.agents.vibey.instructions import InstructionFile, load_instruction_files
from modules.agents.vibey.prompt_snapshot import (
    with_folder, Prefix, State as PromptState, SnapshotStore, candidate_prefix, decide, frozen_tools, route_identity,
)
from modules.agents.vibey.media import MediaSnapshots
from modules.agents.vibey.models import HubModelRouter, ProviderFactory, registry_providers, selection_from_hop
from modules.agents.vibey.native_search_recovery import (
    SEARCH_TOOLS, interrupted_native_searches, response_recovery_metadata, should_switch, turn_recovery_facts,
)
from modules.agents.vibey.prompt import EnvironmentValue, current_environment
from modules.agents.vibey.system_blocks import SystemBlocks, split_system
from modules.agents.vibey.source_filter import (
    LOCAL_TOOL_HOOKS, RECOVERY_MARKER, LocalFilter, filter_local_tools, filters_jobs, interrupted_local_result,
)
from modules.agents.vibey.store import AdapterTranscriptStore
from modules.agents.vibey.tools import ToolSuite, hosted_tools, local_tool_suite
from modules.agents.base import AGENT_RUNTIME_TURN_KEY, AgentRequest, BaseAgent
from modules.agents.catalog import display_name_for_backend
from modules.im.base import FileAttachment
from storage import message_deliveries as delivery_store, turn_speech
from storage.agent_session_rows import session_route_settings, session_speed
from storage.agent_transcript import (
    INPUT_TYPES,
    MESSAGE_TURN_ID_SQL,
    RESPONSE_TYPES,
    SQLiteTranscriptStore,
    TranscriptError,
    call_instance_result,
    committed_final,
    continuation_prefix,
    continued_display,
    prefix_before_steer,
    join_continuation,
    final_outcome,
    render_text,
    text_parts,
)
from storage.db import get_cached_sqlite_engine
from storage.models import agent_events, agent_runs, agent_sessions, agents, message_deliveries, messages, session_turns
from storage.payload_blobs import hydrate_tool_result
from storage.rooms import topic_of
from storage.vibey_recovery import VIBEY_RECOVERY_INPUT_PREDICATE
from vibe.i18n import t as i18n_t

logger = logging.getLogger(__name__)

BACKEND = "vibey"
# Final responses whose empty text is explained by the stop itself (loop-control.md section 2).
_EXPLAINED_STOPS = ("length", "refusal", "safety")
_COMPLETED = ("completed", "ended_by_hook")
# A transient source failure may use the existing bounded continuation policy; a silent normal stop gets one
# transcript-only continuation before the ordinary empty-response failure is delivered.
_MAX_AUTO_CONTINUATIONS = 5
# How a response ends whose connection broke or fell silent; a provider's own error is neither.
_BROKEN_CONNECTION = frozenset({"network", "stalled", "interrupted"})
_JOB_PRUNE_INTERVAL_S = 3600.0
_DELIVERY_TURN_RECOVERY_STATES = ("claimed", "interrupt_waiting")
_DELIVERY_TARGET_RECOVERY_STATES = ("steering", "reconciling_steer")
_NONTERMINAL_TURN_STATES = ("waiting", "starting", "active")


#: ``Agent.max_tokens`` for every Turn: the resolved hop's budgeted maximum decides the output (``budgeted``).
_NO_OUTPUT_CAP = 1 << 30
#: A failure's diagnostic in the service log: one redacted line, bounded, never a payload.
_LOGGED_DIAGNOSTIC_CHARS = 500
#: The served hop names what the gateway's ``x-avibe-served-hop`` header said, so it is bounded and kept on the line.
_LOGGED_HOP_CHARS = 200


def _visible(message: AssistantMessage) -> Callable[[str], str]:
    """What hides a response's controls from its display: one that broke off can end inside a control."""
    return strip_cut_controls if message.stop_reason in ("error", "aborted") else strip_silent_blocks


def _loggable(text: str, limit: int = _LOGGED_DIAGNOSTIC_CHARS) -> str:
    """``text`` as one redacted log field: whitespace collapsed, so it cannot start a line of its own, and bounded."""
    from core.agent_core.ai.errors import redact_provider_text

    line = " ".join(redact_provider_text(text).split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _hub_error_kind(kind: Optional[str]) -> Optional[str]:
    """Only engine-named kinds are attributable to a model source."""
    return kind if kind in NAMED_ERROR_KINDS else None


def _is_quiet_refusal(message: Optional[AssistantMessage]) -> bool:
    """Whether a silent refusal ends (or yields to a steer) quietly with a partner notice."""
    return bool(message is not None and getattr(message, "refusal_quiet", False))


def _terminal_refusal_notice(message: Optional[AssistantMessage]) -> Any:
    """The refusal notice carried by a failing silent refusal that ends the Turn."""
    if (
        message is None
        or _is_quiet_refusal(message)
        or message.stop_reason != "refusal"
        or has_reply(message)
        or message.tool_calls
    ):
        return None
    return getattr(message, "refusal_notice", None)


@dataclass(frozen=True, repr=False)
class _FolderInputs:
    sections: list[RenderedPromptBlock]
    catalog: dict | None
    files: Sequence[InstructionFile]
    environment: dict[str, str]
    rg: bool
    key: list[str] | None
    reuse: Prefix | None = None
    defer_command_path: bool = False


@dataclass(frozen=True, repr=False)
class _PreparedPrompt:
    state: PromptState
    candidate: Prefix


@dataclass(frozen=True)
class _Route:
    """What a Turn's next model request asks for: the model, its reasoning effort, and the processing tier
    (``"fast"``, or None for standard)."""

    model: str
    reasoning_effort: Optional[str]
    speed: Optional[str]


@dataclass
class _Run:
    """One Turn's state, published before its first await (``handle_message``)."""

    request: AgentRequest
    session_id: str
    turn_id: str
    instance: str
    agent: Optional[Agent] = None
    router: Optional[HubModelRouter] = None
    # What dispatch resolved for the Turn, then what its Session asks for at each later request (``_follow_session``).
    route: Optional[_Route] = None
    cwd: str = ""
    source_filter: bool = False
    instructions_notice: Optional[str] = None
    settled: bool = False
    reason: Optional[str] = None
    # The error that decided ``reason`` (``RunEnded.cause``): the failure's kind, text, and Model Hub attribution.
    cause: Optional[AgentError] = None
    # Whether core committed an overflow cut for the next request (``RunEnded.overflow_relieved``).
    overflow_relieved: bool = False
    # Model Hub's copy for a route it refused during the run (``_preflight``), and the refusal itself:
    # the failure notice reads its next step (and the Source it names) from the refusal, not the copy.
    refusal: Optional[str] = None
    refusal_cause: Optional[BaseException] = None
    errors: list[AgentError] = field(default_factory=list)
    final_row: Optional[str] = None
    tool_calls: dict[str, ToolCallBlock] = field(default_factory=dict)
    tool_responses: dict[str, str] = field(default_factory=dict)
    # This run's committed responses by row id, for delivering them; released with the run.
    responses: dict[str, AssistantMessage] = field(default_factory=dict)
    # The loop's decision for each response whether it replies (``has_reply``), committed with its row.
    replied: dict[str, bool] = field(default_factory=dict)
    # The row of an answer that broke off, held until a newer response replaces it or the Turn ends on it.
    half: Optional[str] = None
    kept_prefix: bool = False
    # A rerun's final as its row committed it, undelivered: preserves pre-upgrade display text.
    committed_display: Optional[str] = None
    # Steer attempts ``Agent.steer`` accepted into this run: reconcile's in-process evidence.
    accepted_steers: set[str] = field(default_factory=set)
    attempt_by_input: dict[str, str] = field(default_factory=dict)
    deferred_steers: tuple[AgentInput, ...] = ()
    #: The inputs the last request took out (``InputsSent``): a retry sends the same ones again.
    sent_inputs: tuple[str, ...] = ()
    steer_admission: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Automatic continuations in this failure episode. Success resets both fields;
    # the initial call is not counted. One proxy reserve may spend the final slot
    # beyond the normal cap, but never reopens the native window.
    continuations: int = 0
    continuation_started_at: Optional[float] = None
    stop_requested: bool = False
    #: The texts of this Turn are read for a slip (``turn_speech.keep_slip``).
    slip: bool = False
    #: Whether its prompt says who writes in a room of a chat app.
    app_rooms: bool = False
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    # When each tool call started (monotonic, ISO-8601), for hosted duration and fallback display facts.
    tool_started: dict[str, tuple[float, str]] = field(default_factory=dict)
    # Committed response rows whose refusal recovery notice was already emitted in this run.
    announced_refusals: set[str] = field(default_factory=set)

    @property
    def came_back(self) -> bool:
        """Words that nobody was told came back to the Session, and nothing new has come in since (``core.closing_slip``).

        The work of the Turn was done by then: whatever becomes of that one more step, it has completed.
        """
        return self.agent is not None and self.agent.closed

    def release_references(self) -> None:
        """Detach finished Turn data even when a traceback retains the run or Agent."""
        # A cancelled event consumer can leave the pump finishing asynchronously.
        # Never change its active rows or mutate a list borrowed by an off-loop reader.
        if self.agent is not None and not self.agent._running:
            self.agent._rows = []
        self.agent = None
        self.router = None
        self.cause = self.refusal_cause = None
        self.errors.clear()
        self.responses.clear()
        self.replied.clear()
        self.tool_calls.clear()
        self.tool_responses.clear()
        self.tool_started.clear()
        self.announced_refusals.clear()
        # Keep admission evidence for steers already in flight.

    @property
    def native_turn_id(self) -> str:
        """``vibey:<adapter instance>:<turn>``: the instance that runs the Turn, for steer reconcile."""
        return f"{BACKEND}:{self.instance}:{self.turn_id}"


@dataclass
class _SessionRuntime:
    """A Session's writer lock and run while some caller holds it; retired when idle."""

    session_id: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    run: Optional[_Run] = None
    cwd: str = ""
    holders: int = 0


_CALL_JOB_SLOT = "call_job_slot_v1"
_DEVICE_ANSWER = (
    "For this device question only, check relevant records with tools, then give the complete verified answer "
    "in one short spoken sentence when possible. Keep any necessary details."
)
_DEVICE_NO_REPLY = "If the user only says goodbye or thanks and asks for nothing,"


class VibeyAgent(BaseAgent):
    """Backend ``vibey``: the first-party agent loop over Avibe's own transcript rows."""

    name = BACKEND

    def __init__(
        self,
        controller: Any,
        *,
        engine: Optional[Engine] = None,
        providers: Optional[ProviderFactory] = None,
        tool_suite: Optional[ToolSuite] = None,
        state_dir: Optional[Path] = None,
        gateway_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        super().__init__(controller)
        self._engine = engine or get_cached_sqlite_engine()
        state = Path(state_dir) if state_dir is not None else paths.get_state_dir() / "agent_core"
        self._state_dir = state
        self.prompt_snapshots = SnapshotStore(state)
        self.media = MediaSnapshots(self._engine, state / "media")
        # The exact bytes of every model request a Turn sends, kept when it does not succeed (``request_artifacts``).
        self.request_artifacts = RequestArtifactStore(state / "model-requests")
        from vibe import __version__

        self._version = __version__
        self._transcript = SQLiteTranscriptStore(self._engine, render=self._committed_display)
        self.store = AdapterTranscriptStore(
            self._transcript,
            self._engine,
            environment=self._input_environment,
            on_response=self._on_response,
            response_metadata=self._response_metadata,
            file_write=self._record_instruction_write,
        )
        self._providers = providers or registry_providers(media_loader=self.media)
        # The client of the Turn's other gateway calls (the hosted-tool executor); None opens one per call.
        self._gateway_client = gateway_client
        # C-9: the Session parts a checkpoint carries (context.md section 9).
        self.context_host = VibeyContextHost(self._engine, environment=self._environment)
        self._tool_suite = tool_suite
        # Per-Session state lives only while a caller holds the Session (``_held``);
        # the last holder retires it, together with the store's per-Session state.
        self._runtimes: dict[str, _SessionRuntime] = {}
        # This adapter instance, named in every native turn id it reports: a steer attempt
        # whose Turn another instance ran (a retired adapter or a previous process) has no
        # live call here that could settle it.
        self._instance = secrets.token_hex(4)
        # Steer attempts whose live call is in flight in this instance: until it returns,
        # that call owns the attempt's receipt.
        self._steering: set[str] = set()
        # J5 while the service runs: when the jobs directory was last pruned, and the pass in flight.
        self._pruned_at: Optional[float] = None
        self._prune_task: Optional[asyncio.Task] = None
        self._media_sweep: Optional[asyncio.Task] = None
        self._startup_recovery_started = False
        self._post_readiness = asyncio.Event()
        self._legacy_jobs: dict[CallInstance, asyncio.Future[Optional[str]]] = {}
        self._legacy_job_task: Optional[asyncio.Task] = None

    # --- BaseAgent -----------------------------------------------------------

    async def handle_message(self, request: AgentRequest) -> None:
        """One Turn, with a single entry and a single exit.

        The Turn's state (its Stop intent, router, and failure route) is published
        before anything is awaited, so a Stop in any phase is honored: before the
        dispatch marks it settles the Turn as stopped with nothing dispatched. Every
        exception raised before settlement goes to the Hub-aware ``_fail``; one raised during
        or after it propagates to ``AgentService``, whose fallback releases the runtime gate;
        every exit closes the router.
        """
        context = request.context
        payload = context.platform_specific or {}
        session_id = self.ensure_agent_session_id(request)
        turn_id = str(payload.get("turn_token") or "").strip()
        input_id = str(payload.get("delivery_id") or "").strip()
        if not session_id or not turn_id or not input_id:
            await self._fail(request, None, f"{display_name_for_backend(BACKEND)} turn has no Session, Turn, or input identity.")
            return
        turn = _Run(request, session_id, turn_id, self._instance)

        cancelled = False
        cleanup_retry = True

        def interrupted() -> bool:
            return cancelled or getattr(self.controller, "shutdown_requested", False) is True

        async def wait_for_writer(delay: float) -> None:
            nonlocal cleanup_retry
            # After the run ended, recording interrupted tools and returned
            # inputs can race the Stop receipt writer. Allow one short retry
            # across all cleanup, never extend an active run's wait on Stop.
            if cleanup_retry and turn.stop_requested and (turn.reason == "aborted" or turn.settled) and not interrupted():
                cleanup_retry = False
                await asyncio.sleep(0.05)
                if not interrupted():
                    return
            # Stop has an event; service shutdown has a flag. Check the latter
            # without making another SQLite attempt on each check.
            loop = asyncio.get_running_loop()
            until = loop.time() + delay
            while not turn.stop_event.is_set() and not interrupted():
                remaining = until - loop.time()
                if remaining <= 0:
                    return
                try:
                    await asyncio.wait_for(turn.stop_event.wait(), min(remaining, 0.05))
                except asyncio.TimeoutError:
                    pass
            raise RunAborted()

        async def execute(runtime: _SessionRuntime) -> None:
            try:
                with capture_model_requests(
                    self.request_artifacts, session_id=session_id, turn_id=turn_id, version=self._version
                ):
                    await self._run_turn(runtime, turn, input_id)
            except RunAborted:
                if cancelled:
                    raise asyncio.CancelledError
                # Resume can write before Agent.run owns the abort. Shutdown
                # leaves this Turn open for the restart, like a cut model call.
                if self._service_stopping(turn):
                    await asyncio.Event().wait()
                await self._settle_stopped(turn)
            except Exception as error:
                if turn.settled:
                    # Raised during or after settlement (its emits, or a failure notice): the
                    # shared owner's fallback releases the runtime gate, so it must see it.
                    raise
                if turn.came_back:
                    logger.warning("Turn %s was done before this", turn_id, exc_info=True)
                    return await self._settle(turn)
                turn.settled = True
                self._log_failure(turn, "error", type(error).__name__, "local", f"turn failed: {error}")
                # Where it was raised, for debugging only: the WARNING above is the failure's one line.
                logger.debug(
                    "Vibey turn %s raised in:\n%s", turn_id, "".join(traceback.format_tb(error.__traceback__))
                )
                await self._release_half(turn, ended=True)
                await self._fail(request, type(error).__name__, f"turn failed: {error}", cause=error)
            finally:
                await self._admit_returned_inputs(turn, defer_continuation=self._service_stopping(turn))
                if (
                    (context.platform_specific or {}).get("vibey_resume")
                    and turn.reason not in _COMPLETED
                    and not self._service_stopping(turn)
                ):
                    # Preflight/Stop can end a rerun before its Agent took the durable inputs.
                    self._schedule_recovery()
                self.store.bind_agent(session_id, None)
                if turn.router is not None:
                    await turn.router.aclose()
                self._prune_jobs_soon()

        async with self._held(session_id, run=turn) as runtime, self._transcript.turn_writes(session_id, wait_for_writer):
            # RunScope joins admitted writes even on cancellation. Signal their
            # backoff *before* cancelling the run, then join through any second
            # cancellation without releasing the Session under a transaction.
            task = asyncio.create_task(execute(runtime))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
                task.cancel()
                joined = asyncio.gather(task, return_exceptions=True)
                while not joined.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(joined)
                raise

    async def _run_turn(self, runtime: _SessionRuntime, turn: _Run, input_id: str) -> None:
        request, session_id = turn.request, turn.session_id
        context = request.context
        # Rows this Turn writes are the Turn's Agent's, from its request snapshot, even if the
        # Session's selected Agent changes while it runs.
        self.store.bind_agent(session_id, request.vibe_agent_name, turn_id=turn.turn_id)
        if await asyncio.to_thread(turn_speech.read, self._engine, turn.turn_id, 'speaks_by_send'):
            request.context.platform_specific['speaks_by_send'] = True
        else:
            request.context.platform_specific.pop('speaks_by_send', None)
        # A transcript resume (a Turn rerun after a restart) gives a job that survived the restart
        # the foreground wait its live call would have, so its real output becomes the call's result.
        resuming = (context.platform_specific or {}).get("vibey_resume") is True
        try:
            await self._resume(runtime, stop=turn.stop_event if resuming else None, wait_for_legacy=True)
        except asyncio.CancelledError:
            if resuming and getattr(self.controller, "shutdown_requested", False) is not True:
                # Cancelled outside a shutdown (the backend disabled or refreshed): the work
                # stops, so the command the wait was for ends with it instead of running on
                # unowned. A shutdown leaves it for the next start's rerun.
                turn.stop_event.set()
                await self._settle_open_calls(runtime, stop=turn.stop_event, wait_for_legacy=True)
            raise
        if resuming:
            turn.slip = await asyncio.to_thread(turn_speech.read, self._engine, turn.turn_id, 'slip')
        if resuming and await self._take_committed_final(turn):
            # The run that died committed the Turn's final: this one ends where that one
            # would have, with no model call. A Stop now loses to it, as it does live.
            self._accept_native_start(request, session_id)
            indicator = getattr(self.controller, "processing_indicator", None)
            if indicator is not None:
                await indicator.delete_ack_message(request)
            await self._settle(turn)
            self._maybe_backfill_session_title(request, session_id)
            return
        if turn.stop_requested:
            return await self._settle_stopped(turn)
        cwd = request.working_path or runtime.cwd
        try:
            turn.router = await self._preflight(turn)
        except Exception as error:
            if self._service_stopping(turn):
                # Stopping the service (its Model Hub gateway first) failed the route, not
                # the Turn: leave it open, as a run cut below is, for the restart.
                await asyncio.Event().wait()
            turn.settled = True
            await self._fail_preflight(request, error)
            return
        if turn.stop_requested:
            return await self._settle_stopped(turn)
        speaks_by_send = bool(context.platform_specific.get("speaks_by_send"))
        # Stop cancels this Turn's wait, never the other Session's flush.
        inputs = asyncio.create_task(self._prompt_inputs(
            request, session_id, cwd, model=turn.router.preflight.endpoint.model_id, speaks_by_send=speaks_by_send,
        ))
        stopped = asyncio.create_task(turn.stop_event.wait())
        try:
            await asyncio.wait((inputs, stopped), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (inputs, stopped):
                if not task.done():
                    task.cancel()
            await asyncio.gather(inputs, stopped, return_exceptions=True)
        if turn.stop_requested:
            return await self._settle_stopped(turn)
        folder = inputs.result()
        builtin_agent = await asyncio.to_thread(self._is_builtin_agent, request)
        turn.app_rooms, speaks_in_apps = await asyncio.to_thread(self._session_app_flags, session_id)
        self._start_agent(
            turn, cwd, folder.environment, speaks_by_send=speaks_by_send, speaks_in_apps=speaks_in_apps,
        )
        turn.agent.defer_command_path = folder.defer_command_path
        prompt_state = (await self._prepare_prompt(
            turn.agent, request, turn.router, folder, builtin_agent=builtin_agent, speaks_by_send=speaks_by_send,
            app_rooms=turn.app_rooms,
        )).state
        turn.instructions_notice = prompt_state.notice
        if speaks_by_send:
            turn.slip = await asyncio.to_thread(self._reads_slips, turn.turn_id, turn.agent.system)
        runtime.cwd = cwd
        # Prepared before anything is dispatched (``core.native_dispatch_phase``).
        message = await self._render_input(session_id, request.message, request.files, request.input_metadata)
        if turn.stop_requested:
            return await self._settle_stopped(turn)
        # Native acceptance materializes the input row the loop consumes, and binds this
        # process's generation: steers held for the Turn are dispatched once its Agent exists.
        self._accept_native_start(request, session_id)
        # The initial request has no earlier work to go on with. Wait for its
        # exact row, not a timeout or a second dispatch of the Turn.
        while not resuming and not await self.store.input_ready(session_id, input_id):
            owner = await asyncio.to_thread(self._active_turn, session_id)
            if not owner or owner['id'] != turn.turn_id or turn.stop_requested or self._service_stopping(turn):
                raise RunAborted()
            manager = getattr(self.controller, 'session_turns', None)
            if manager is not None and hasattr(type(manager), 'retry_vibey_start_receipt'):
                manager.retry_vibey_start_receipt(context)
            try:
                await asyncio.wait_for(turn.stop_event.wait(), 0.1)
            except asyncio.TimeoutError:
                pass
        indicator = getattr(self.controller, "processing_indicator", None)
        if indicator is not None:
            # The ack message goes once the native write is accepted, as for the other backends.
            await indicator.delete_ack_message(request)
        accept_catalog(self.controller, context, prompt_state.snapshot.prefix.catalog, backend=BACKEND)
        agent_input: Optional[AgentInput] = AgentInput(input_id, message)
        platform_specific = context.platform_specific or {}
        transcript_resume = platform_specific.get("vibey_resume") is True
        resume_turn_inputs = (
            await asyncio.to_thread(
                self._resume_turn_inputs, session_id, platform_specific.get("vibey_source_turn_id")
            )
            if platform_specific.get("vibey_source_turn_id")
            else None
        )
        pending_retried = False
        while agent_input is not None:
            if turn.stop_requested:
                # A Stop acknowledged before this run could abort: no run starts. An input
                # left unconsumed is admitted at the Session's next resume (T3).
                turn.reason = "aborted"
                break
            stream = (
                turn.agent.resume(
                    agent_input,
                    turn_id=turn.turn_id,
                    turn_inputs=resume_turn_inputs,
                    pending_inputs=await self._resume_steers(turn),
                )
                if transcript_resume
                else turn.agent.run(agent_input, turn_id=turn.turn_id, turn_inputs=resume_turn_inputs or ())
            )
            turn.deferred_steers = ()
            transcript_resume = False
            resume_turn_inputs = None
            async for event in stream:
                await self._on_event(turn, event)
            if await self._claim_local_resume(turn):
                # The Agent closed admission and joined its writes. Recover the
                # same transcript, not a second native start or a new Delivery.
                if await self._take_committed_final(turn):
                    # A committed answer can still have unstored steers. Close
                    # them under the same receipt fence as an ordinary final.
                    turn.cause = None
                    agent_input = await self._continuing_input(turn)
                    if agent_input is not None:
                        turn.final_row = turn.committed_display = None
                    continue
                turn.deferred_steers = await turn.agent.take_pending_inputs()
                if not await self._resume(runtime, stop=turn.stop_event, wait_for_legacy=True, pending=turn.deferred_steers):
                    break  # Never send a request with unresolved tool calls.
                if self._service_stopping(turn):
                    break
                resume_turn_inputs = await asyncio.to_thread(self._resume_turn_inputs, session_id, turn.turn_id)
                turn.reason = turn.cause = None
                turn.overflow_relieved = False
                transcript_resume = True
                continue
            if self._can_auto_continue(turn) and (
                turn.continuations < _MAX_AUTO_CONTINUATIONS or await self._native_search_switch_available(turn)
            ):
                if turn.continuation_started_at is None:
                    turn.continuation_started_at = time.monotonic()
                # Finish T2 before asking the same Agent to build its next request.
                # Accepted P1 inputs enter context unless the native continuation still
                # requires a tool-result-only user message; those restore to its queue.
                await self._settle_left_open(runtime)
                ready = await self._wait_auto_continue(turn)
                if ready:
                    # A kept prefix precedes any steer admitted for the next request.
                    await self._keep_interrupted_prefix(turn)
                resume_turn_inputs = await self._admit_returned_inputs(turn, defer_continuation=True)
                if ready:
                    turn.continuations += 1
                    turn.reason = None
                    turn.cause = None
                    turn.overflow_relieved = False
                    turn.final_row = None
                    transcript_resume = True
                    continue
                # Stop/backoff exhaustion ended the continuation we deferred T3 for.
                await self._resume(runtime)
            if not pending_retried and await self._can_redeliver_pending(turn):
                # T3 admits only untouched inputs. A transcript resume uses
                # their original IDs and the already committed tool results.
                resume_turn_inputs = await self._admit_returned_inputs(turn)
                if resume_turn_inputs and not turn.stop_requested:
                    pending_retried = True
                    self._log_failure(turn, "error", turn.cause.kind, turn.cause.origin, turn.cause.message)
                    await emit_output(
                        self.controller, context, Notice(error_text(turn.cause.kind, self._language()))
                    )
                    turn.reason = turn.cause = None
                    turn.overflow_relieved = False
                    transcript_resume = True
                    continue
            agent_input = await self._continuing_input(turn)
        if self._cut_by_service_stop(turn):
            # Stopping the service (its Model Hub gateway first) ended this run, not
            # anything the Turn did. Leave the Turn open: startup recovery runs T2 and
            # continues it from the committed transcript (vibey-restart-auto-resume.md).
            await asyncio.Event().wait()
        if turn.reason not in _COMPLETED:
            await self._settle_left_open(runtime)
        await self._settle(turn)
        self._maybe_backfill_session_title(request, session_id)

    async def _take_committed_final(self, run: _Run) -> bool:
        """Whether the Turn's transcript already holds its final response, which the run then takes.

        Its replied decision is the one its row's type was committed by (``final_outcome``).
        """
        found = await asyncio.to_thread(self._committed_final, run.session_id, run.turn_id)
        if found is None:
            return False
        row_id, message_type, message, display = found
        run.final_row, run.reason = row_id, "completed"
        run.responses[row_id] = message
        # An empty answer broken off for safety, whose line this process died before adding, is no silence the model chose.
        cut = message.stop_reason == "safety" and not has_reply(message)
        run.replied[row_id] = _is_quiet_refusal(message) or (message_type != "error" and not cut)
        run.committed_display = display
        return True

    def _committed_final(
        self, session_id: str, turn_id: str
    ) -> Optional[tuple[str, str, AssistantMessage, Optional[str]]]:
        """Read the model response and the display inputs for a final not yet delivered."""
        with self._engine.connect() as conn:
            final = committed_final(conn, session_id, turn_id)
            row = (
                conn.execute(
                    select(messages.c.content_json, messages.c.content_text).where(messages.c.id == final.row_id)
                ).first()
                if final is not None
                else None
            )
        if final is None or row is None:
            return None
        try:
            content = json.loads(row.content_json or "{}")
            message = message_from_dict(content["model"]["message"])
        except (TypeError, ValueError, KeyError):
            logger.warning("Vibey could not read the committed final %s of Turn %s", final.row_id, turn_id)
            return None
        if not isinstance(message, AssistantMessage):
            return None
        quiet = bool(getattr(final, "refusal_quiet", False))
        notice = getattr(final, "refusal_notice", None)
        changes: dict[str, Any] = {}
        if quiet and hasattr(message, "refusal_quiet"):
            changes["refusal_quiet"] = True
        if notice is not None and hasattr(message, "refusal_notice"):
            changes["refusal_notice"] = notice
        if changes:
            message = replace(message, **changes)
        display = "" if quiet else (None if "kind" in content else str(row.content_text or ""))
        return final.row_id, final.message_type, message, display

    def _cut_by_service_stop(self, run: _Run) -> bool:
        """Whether a run that did not complete ended while the service was stopping."""
        return bool(run.reason not in _COMPLETED and not run.final_row and self._service_stopping(run))

    def _service_stopping(self, run: _Run) -> bool:
        """Whether the service is stopping under a run nobody asked to stop."""
        return not run.stop_requested and getattr(self.controller, "shutdown_requested", False) is True

    def _resume_turn_inputs(self, session_id: str, source_turn_id: Any) -> tuple[int, ...]:
        """Committed inputs of the failed task, including steers across its retry ancestry."""
        if not isinstance(source_turn_id, str) or not source_turn_id:
            return ()
        from core.backend_failure_retry import vibey_retry_ancestry

        pins: set[int] = set()
        with self._engine.connect() as conn:
            for ancestor in vibey_retry_ancestry(conn, session_id, source_turn_id):
                pins.update(conn.execute(
                    select(messages.c.context_seq)
                    .select_from(message_deliveries.join(messages, message_deliveries.c.message_id == messages.c.id))
                    .where(
                        message_deliveries.c.turn_id == ancestor,
                        messages.c.session_id == session_id,
                        messages.c.context_seq.is_not(None),
                        messages.c.type.in_(INPUT_TYPES),
                    )
                ).scalars())
        return tuple(sorted(pins))

    async def _claim_local_resume(self, run: _Run) -> bool:
        # Named outcomes have their own policies. Don't continue through a
        # broken invariant, malformed checkpoint or unreleased foreground job.
        cause = run.cause
        if (run.stop_requested or self._service_stopping(run) or run.came_back or run.final_row
                or run.reason != 'error' or cause is None or cause.origin != 'local'
                or cause.kind in NAMED_ERROR_KINDS
                or cause.kind in {'TranscriptError', 'UnsupportedResume', 'ForegroundCleanupError',
                                  'AssertionError', 'UnicodeEncodeError', 'UnicodeDecodeError'}
                # If another error came first, the failed sweep is only a diagnostic.
                or any(error.kind == 'ForegroundCleanupError' for error in run.errors)):
            return False
        return await self._transcript.claim_local_resume(run.session_id, run.turn_id, run.native_turn_id)

    @staticmethod
    def _can_auto_continue(run: _Run) -> bool:
        """Whether the failed request can safely be retried from committed context."""

        cause = run.cause
        return bool(
            not run.stop_requested
            and not run.came_back
            and run.reason == "error"
            and not run.final_row
            and cause is not None
            and cause.origin == "source"
            and cause.continuable
        )

    async def _wait_auto_continue(self, run: _Run) -> bool:
        """Honor Retry-After and one failure episode's budget, with Stop owning the wait.

        Success ends the episode. Consecutive failures spend one window, including
        request duration and recovery work, not just backoff. Expiry never interrupts
        a running request; a qualifying cut-off may spend one final proxy reserve.
        """
        if run.stop_requested:
            run.reason = "aborted"
            return False
        if not self._can_auto_continue(run):
            return False
        policy = run.agent.retry
        elapsed = time.monotonic() - run.continuation_started_at
        backoff = min(policy.max_delay_s, policy.initial_delay_s * 2**run.continuations)
        delay = max(backoff, run.cause.retry_after_s or 0.0)
        if elapsed + delay >= policy.max_elapsed_s:
            # A streamed native request can itself consume the remaining window. Reserve one final
            # proxy attempt rather than ending before the alternate path was tried; its normal delay
            # (including Retry-After) still holds, and a proxy failure gets no renewed window.
            if not await self._native_search_switch_available(run):
                return False
        try:
            await asyncio.wait_for(run.stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
        if run.stop_requested:
            run.reason = "aborted"
            return False
        if time.monotonic() - run.continuation_started_at >= policy.max_elapsed_s:
            if not await self._native_search_switch_available(run):
                return False
            # Spend the episode's final reserve slot, even if time expired before
            # the ordinary attempt cap. A second tool cannot obtain another reserve.
            run.continuations = _MAX_AUTO_CONTINUATIONS
        return True

    def _accept_native_start(self, request: AgentRequest, session_id: str) -> None:
        # The native start records the request this Turn runs with, which a restart rerun keeps.
        if request.context.platform_specific is None:
            request.context.platform_specific = {}
        handoff = request.input_metadata.handoff if request.input_metadata else None
        request.context.platform_specific["vibey_execution"] = {
            "agent_id": request.vibe_agent_id,
            "agent_name": request.vibe_agent_name,
            "model": request.vibe_agent_model,
            "reasoning_effort": request.vibe_agent_reasoning_effort,
            "system_prompt": request.vibe_agent_system_prompt,
            # Acceptance spends the switch marker before the input enters the transcript.
            **({"handoff": handoff} if handoff else {}),
        }
        self.bind_agent_session_id(request, session_id)
        mark_backend_dispatch_attempted(request.context)
        self.mark_runtime_turn_started(request.context)

    async def _settle_stopped(self, turn: _Run) -> None:
        """A Stop before the loop started: the Turn settles as stopped, nothing dispatched."""
        turn.reason = "aborted"
        await self._settle(turn)

    async def handle_stop(self, request: AgentRequest) -> bool:
        run = self._stop_target(request)
        if run is None:
            request.stop_failure_reason = "not_active"
            return False
        run.stop_requested = True
        run.stop_event.set()
        if run.agent is not None:
            run.agent.abort("stopped by user")
        return True

    def _stop_target(self, request: AgentRequest) -> Optional[_Run]:
        """The Turn a Stop addresses: by its Session, or by the runtime key the shared layer gates on.

        An IM ``/stop`` names no Session; like the other backends, it finds the Turn by
        the runtime identity ``AgentService`` stamped on the request.
        """
        runtime = self._runtimes.get(self._session_id(request.context) or "")
        if runtime is not None and runtime.run is not None:
            return runtime.run
        payload = getattr(request.context, "platform_specific", None) or {}
        key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip() or self.runtime_turn_key(request)
        return next(
            (rt.run for rt in self._runtimes.values() if rt.run is not None and self.runtime_turn_key(rt.run.request) == key),
            None,
        )

    async def clear_sessions(self, session_key: str) -> int:
        cleared = 0
        for runtime in list(self._runtimes.values()):
            run = runtime.run
            if run is not None and run.request.session_key == session_key:
                run.stop_requested = True
                run.stop_event.set()
                if run.agent is not None:
                    run.agent.abort("session cleared")
                cleared += 1
        return cleared

    async def reset_conversation(self, session_id: str, *, notice: str) -> dict[str, Any]:
        """Cut only while we own the same writer used by Turns and T2 recovery."""
        async with self._held(session_id, wait=False) as runtime:
            if runtime is None:
                return {"ok": False, "code": "session_reset_busy"}
            try:
                settled = await self._settle_left_open(runtime, resetting=True)
            except TranscriptError as error:
                # Never infer that T2/T3 are empty from a failed read. Storage
                # must prove both independently before it can accept this cut.
                if error.model_row is None:
                    return {"ok": False, "code": "session_reset_busy"}
                return await self.store.reset_conversation(session_id, notice=notice, unreadable=error)
            if not settled:
                return {"ok": False, "code": "session_reset_busy"}
            # An accepted input may not have entered the old transcript yet (T3). It belongs before the cut.
            for item in await self._recovered_inputs(session_id):
                await self.store.consume_input(session_id, item.message_id, item.message)
            return await self.store.reset_conversation(session_id, notice=notice)

    def runtime_turn_keys(self) -> set[str]:
        return {self.runtime_turn_key(rt.run.request) for rt in self._runtimes.values() if rt.run is not None}

    def runtime_turn_keys_for_session_key(self, session_key: str) -> set[str]:
        return {
            self.runtime_turn_key(rt.run.request)
            for rt in self._runtimes.values()
            if rt.run is not None and rt.run.request.session_key == session_key
        }

    async def recover_runtime_state(self, session_id: Optional[str] = None) -> list[str]:
        """One settlement pass outside a Turn: T2 and T3 admission; return the unsettled Sessions.

        Candidates come from the rows: Sessions whose context can hold an open call, and
        Sessions with accepted inputs no run consumed. Each runs the same resume a Turn
        runs (T2 and T3, no model call). A Session a run holds is skipped: its own resume
        settles it. So is a Session whose open call has a running job and an unsettled
        Turn: the Turn owner either continues that Turn, whose own resume waits for the
        job, or settles it after asking for this Session alone (``session_id``), which
        hands the job over as before (``vibey-restart-auto-resume.md``). Settled-job
        bookkeeping is scheduled separately after readiness; it is not recovery evidence.
        Never reports success over a failure; ``VibeyRecovery`` owns the retries. The first
        pass of the process also starts the media sweep.
        """
        if self._media_sweep is None:
            self._media_sweep = asyncio.create_task(self._sweep_media(), name="vibey-agent-media-sweep")
        self._startup_recovery_started = True
        explicit = session_id is not None
        candidates_started_at = time.monotonic()
        candidates = [session_id] if session_id else await self._recovery_candidates_async()
        logger.info(
            "Startup phase=vibey_recovery_candidates duration_ms=%d candidates=%d",
            round((time.monotonic() - candidates_started_at) * 1000),
            len(candidates),
        )
        unsettled: list[str] = []
        if len(candidates) <= 1:
            for candidate in candidates:
                async with self._held(candidate, wait=False) as runtime:
                    if runtime is None:
                        continue
                    try:
                        if not await self._resume(runtime, defer_continued=not explicit):
                            unsettled.append(candidate)
                    except Exception:
                        logger.exception("Vibey could not settle Session %s outside a Turn", candidate)
                        unsettled.append(candidate)
        else:
            limit = asyncio.Semaphore(4)

            async def _recover_one(candidate: str) -> Optional[str]:
                async with limit:
                    async with self._held(candidate, wait=False) as runtime:
                        if runtime is None:
                            return None
                        try:
                            if not await self._resume(runtime, defer_continued=not explicit):
                                return candidate
                        except Exception:
                            logger.exception("Vibey could not settle Session %s outside a Turn", candidate)
                            return candidate
                        return None

            results = await asyncio.gather(*(_recover_one(candidate) for candidate in candidates))
            unsettled = [candidate for candidate in results if candidate is not None]
        logger.info(
            "Startup phase=vibey_recovery_prune duration_ms=0 unsettled=%d deferred=true",
            len(unsettled),
        )
        return unsettled

    async def _recovery_candidates_async(self) -> list[str]:
        def timed(query):
            before = time.monotonic()
            sessions = query()
            return sessions, round((time.monotonic() - before) * 1000)

        started = time.monotonic()
        (tails, tail_ms), (inputs, input_ms) = await asyncio.gather(
            asyncio.to_thread(timed, self._sessions_with_open_tail),
            asyncio.to_thread(timed, self._sessions_with_unconsumed_inputs),
        )
        logger.info(
            "Vibey recovery queries parallel_ms=%d open_tails=%d unconsumed_inputs=%d "
            "open_tail_ms=%d unconsumed_inputs_ms=%d",
            round((time.monotonic() - started) * 1000),
            len(tails),
            len(inputs),
            tail_ms,
            input_ms,
        )
        return sorted({*tails, *inputs})

    def _recovery_candidates(self) -> list[str]:
        started = time.monotonic()
        tails = self._sessions_with_open_tail()
        inputs_started = time.monotonic()
        inputs = self._sessions_with_unconsumed_inputs()
        logger.info(
            "Vibey recovery queries open_tail_ms=%d unconsumed_inputs_ms=%d",
            round((inputs_started - started) * 1000), round((time.monotonic() - inputs_started) * 1000),
        )
        return sorted({*tails, *inputs})

    def _durable_recovery_turn_query(self, *, include_id: bool = False):
        columns = (session_turns.c.session_id, session_turns.c.id) if include_id else (session_turns.c.session_id,)
        return select(*columns).where(
            session_turns.c.backend == BACKEND,
            session_turns.c.state.in_(_NONTERMINAL_TURN_STATES),
        )

    def _durable_recovery_query(self):
        unfinished_run_statuses = ("pending", "queued", "processing", "running")
        def delivery_source(states: tuple[str, ...], alias: str):
            values = ", ".join(f"'{state}'" for state in states)
            return sql_text(
                "select distinct state, session_id, turn_id, current_target_turn_id "
                "from message_deliveries indexed by ix_message_deliveries_recovery_owner "
                f"where state in ({values})"
            ).columns(
                state=message_deliveries.c.state.type,
                session_id=message_deliveries.c.session_id.type,
                turn_id=message_deliveries.c.turn_id.type,
                current_target_turn_id=message_deliveries.c.current_target_turn_id.type,
            ).subquery(alias)

        delivery_by_turn_rows = delivery_source(_DELIVERY_TURN_RECOVERY_STATES, "recovery_turn_deliveries")
        delivery_by_target_rows = delivery_source(_DELIVERY_TARGET_RECOVERY_STATES, "recovery_target_deliveries")
        delivery_by_turn = select(delivery_by_turn_rows.c.session_id).select_from(
            delivery_by_turn_rows.join(
                session_turns,
                delivery_by_turn_rows.c.turn_id == session_turns.c.id,
            )
        ).where(session_turns.c.backend == BACKEND)
        delivery_by_target = select(delivery_by_target_rows.c.session_id).select_from(
            delivery_by_target_rows.join(
                session_turns,
                delivery_by_target_rows.c.current_target_turn_id == session_turns.c.id,
            )
        ).where(session_turns.c.backend == BACKEND)

        return union(
            delivery_by_turn,
            delivery_by_target,
            select(agent_runs.c.session_id).where(
                agent_runs.c.run_type == "agent_run",
                or_(agent_runs.c.agent_backend == BACKEND, agent_runs.c.agent_name == BACKEND),
                agent_runs.c.session_id.is_not(None),
                agent_runs.c.status.in_(unfinished_run_statuses),
            ),
        )

    def _unsettled_interrupted_sessions_query(self):
        """Find only the latest transcript tail of an interrupted Vibey Session.

        Terminal outcome is ownership evidence, not recovery evidence. The latest
        response must still contain more tool calls than durable results after it;
        normal stopped/canceled history therefore contributes no candidate.
        """
        return sql_text(
            f"""
            WITH interrupted_sessions AS (
                SELECT session_id
                FROM session_turns
                WHERE terminal_outcome = 'failed'
                  AND backend = 'vibey'
                  AND state = 'terminal'
                UNION
                SELECT session_id
                FROM session_turns
                WHERE terminal_outcome = 'canceled'
                  AND backend = 'vibey'
                  AND state = 'terminal'
            )
            SELECT interrupted_sessions.session_id
            FROM interrupted_sessions
            WHERE EXISTS (
                -- Read the payload once. Select the latest response BEFORE
                -- filtering: a later error/result can replace an open call.
                SELECT 1 FROM (
                    SELECT context_seq, content_json
                    FROM messages
                    WHERE messages.session_id = interrupted_sessions.session_id
                      AND context_seq IS NOT NULL
                      AND type IN ('assistant', 'output', 'result', 'error')
                    ORDER BY context_seq DESC
                    LIMIT 1
                ) AS tail
                -- Most responses contain one text block. SQLite can reuse
                -- the parsed document without materializing that block via
                -- json_each and then parsing its (possibly large) value again.
                WHERE CASE
                    WHEN NOT json_valid(tail.content_json) THEN 0
                    WHEN json_array_length(tail.content_json, '$.model.message.content') = 1
                         AND json_type(tail.content_json, '$.model.message.content[0]') = 'object'
                        THEN json_extract(tail.content_json, '$.model.message.content[0].type') = 'tool_call'
                    ELSE (
                        SELECT count(*)
                        FROM json_each(tail.content_json, '$.model.message.content') AS blocks
                        WHERE json_extract(blocks.value, '$.type') = 'tool_call'
                    )
                END > (
                    SELECT count(*)
                    FROM agent_events
                    WHERE agent_events.session_id = interrupted_sessions.session_id
                      AND agent_events.event_type = 'tool_result'
                      AND agent_events.context_seq > tail.context_seq
                )
            )
            """
        )

    def _durable_recovery_sessions(self) -> set[str]:
        """Additional durable owners beyond the nonterminal Turns already loaded.

        The transcript check is exact, but it must not begin by walking all
        historical responses. A live/non-terminal Vibey Turn is the durable owner
        for a crash, Stop, backend switch, or fork boundary; an unfinished Vibey
        Agent Run is the legacy/Workbench owner for work that had not settled.
        Terminal interrupted Turns are considered only through the latest Session
        tail and only while that tail still has an unmatched tool call.
        """
        with self._engine.connect() as conn:
            started = time.monotonic()
            candidates = set(conn.execute(self._durable_recovery_query()).scalars())
            interrupted_started = time.monotonic()
            candidates.update(conn.execute(self._unsettled_interrupted_sessions_query()).scalars())
            logger.info(
                "Vibey recovery queries delivery_run_ms=%d interrupted_ms=%d",
                round((interrupted_started - started) * 1000), round((time.monotonic() - interrupted_started) * 1000),
            )
        return {str(session_id) for session_id in candidates if session_id is not None}

    def _durable_recovery_turns(self) -> dict[str, set[str]]:
        with self._engine.connect() as conn:
            rows = conn.execute(self._durable_recovery_turn_query(include_id=True)).all()
        turns: dict[str, set[str]] = {}
        for session_id, turn_id in rows:
            turns.setdefault(str(session_id), set()).add(str(turn_id))
        return turns

    def _schedule_recovery(self) -> None:
        """Hand what this Turn could not settle to the process's recovery owner."""
        recovery = getattr(self.controller, "vibey_recovery", None)
        if recovery is not None:
            recovery.ensure()

    def schedule_post_readiness_maintenance(self) -> None:
        """Start deferred job lookup and settled-job bookkeeping after readiness."""
        self._post_readiness.set()
        self._schedule_legacy_jobs()
        self._prune_jobs_soon()

    def _schedule_legacy_jobs(self) -> None:
        if not self._post_readiness.is_set() or not any(not future.done() for future in self._legacy_jobs.values()):
            return
        if self._legacy_job_task is None or self._legacy_job_task.done():
            self._legacy_job_task = asyncio.create_task(self._resolve_legacy_jobs(), name="vibey-legacy-job-lookup")

    async def stop_legacy_job_lookup(self) -> None:
        """Join the current worker slice and release the scan's directory cursor."""
        task, self._legacy_job_task = self._legacy_job_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _resolve_legacy_jobs(self) -> None:
        scan = self._tools().find_legacy_jobs
        assert scan is not None
        while batch := {call: future for call, future in self._legacy_jobs.items() if not future.done()}:
            started = time.monotonic()
            try:
                async for call, job_id in scan(set(batch)):
                    logger.info(
                        "Vibey job lookup session=%s response=%s call=%s path=fallback outcome=%s seconds=%.3f",
                        call.session_id, call.response_id, call.tool_call_id,
                        "hit" if job_id is not None else "miss", time.monotonic() - started,
                    )
                    batch[call].set_result(job_id)
            except Exception:
                logger.exception("Vibey legacy job lookup failed; remaining calls are still open")
                await asyncio.sleep(5)

    def _prune_jobs_soon(self) -> None:
        """J5 while the service runs: runs create jobs, so a run's end prunes, at most hourly, off the Turn."""
        if self._pruned_at is not None and time.monotonic() - self._pruned_at < _JOB_PRUNE_INTERVAL_S:
            return
        if self._prune_task is not None and not self._prune_task.done():
            return
        self._prune_task = asyncio.create_task(self._prune_settled_jobs(), name="vibey-agent-job-prune")

    async def _prune_settled_jobs(self) -> None:
        """J5: remove finished jobs whose call has a durable result and whose Watch settled."""
        started = self._pruned_at = time.monotonic()
        report = PrunePass()
        try:
            suite = self._tools()
            if suite.prune is None:
                return
            await suite.prune(self._job_call_settled, report)
        except asyncio.CancelledError:
            report.stop = "cancelled"
            self._log_prune_pass(report, started, logging.INFO)
            raise
        except Exception:
            report.stop = "error"
            self._log_prune_pass(report, started, logging.WARNING)
        else:
            self._log_prune_pass(report, started, logging.INFO)

    def _log_prune_pass(self, report: PrunePass, started: float, level: int) -> None:
        logger.log(
            level,
            "Vibey pruned %d settled job(s) examined=%d removed=%d "
            "skipped_young=%d skipped_unsettled=%d skipped_watch_owned=%d skipped_vanished=%d "
            "skipped_invalid=%d skipped_unexpected_shape=%d skipped_empty=%d skipped_running=%d skipped_io_error=%d "
            "deferred=%d elapsed_seconds=%.3f stop=%s cursor_start=%d cursor_end=%d list_size=%d",
            report.removed, report.examined, report.removed,
            *(report.skipped[reason] for reason in (
                "young", "unsettled", "watch_owned", "vanished", "invalid", "unexpected_shape", "empty", "running", "io_error",
            )),
            report.deferred, time.monotonic() - started, report.stop,
            report.cursor_start, report.cursor_end, report.list_size,
        )

    async def _sweep_media(self) -> None:
        """Remove the media files no row registers, once per process, off the loop (``MediaSnapshots.sweep``)."""
        try:
            removed, freed = await asyncio.to_thread(self.media.sweep)
        except Exception:
            logger.exception("Vibey media sweep failed")
            return
        if removed:
            logger.info("Vibey removed %d unregistered media file(s), %d bytes", removed, freed)

    def _job_call_settled(self, meta: Any) -> bool:
        """Whether the job's call instance has a durable ``tool_result`` row (the adapter's half of J5).

        Matched in context order, never by time: a provider may reuse a tool-call id,
        and an earlier call's result does not settle a later one.
        """
        call = call_instance(meta)
        if call is None:
            return False
        with self._engine.connect() as conn:
            return call_instance_result(conn, call.session_id, call.response_seq, call.tool_call_id) is not None

    async def prepare_resume_binding(self, *, base_session_id: str, session_key: str, working_path: str) -> None:
        """Nothing to prepare: the transcript is the Session's own rows, read at the next run."""
        return None

    def backend_alive(self, context: Any) -> Optional[bool]:
        runtime = self._runtimes.get(self._session_id(context) or "")
        return True if runtime is not None and runtime.run is not None else None

    def condense(self, session_id: str) -> Optional[bool]:
        """``Agent.condense`` for the Turn this Session is in; None outside one."""
        run = self._run_for(session_id, None)
        return run.agent.condense() if run is not None and run.agent is not None and not run.settled else None

    # --- steering (core.agent_steering) --------------------------------------

    def steering_native_turn_id(self, target: ActiveSteerTarget) -> Optional[str]:
        run = self._run_for(self._session_id(target.context), target.logical_turn_id)
        return run.native_turn_id if run is not None else None

    async def steer_active_turn(self, request: SteerRequest, target: ActiveSteerTarget) -> SteerResult:
        run = self._run_for(request.target_session_id, request.expected_logical_turn_id)
        if run is None or request.expected_native_turn_id != run.native_turn_id:
            return steer_result(SteerOutcome.NOT_ACTIVE, reason="not_active")
        self._steering.add(request.attempt_id)
        try:
            return await self._steer(run, request)
        finally:
            self._steering.discard(request.attempt_id)

    async def _steer(self, run: _Run, request: SteerRequest) -> SteerResult:
        try:
            message_id, bot_im, person = await asyncio.to_thread(self._attempt_leader, request.attempt_id, run.turn_id)
            if message_id is None:
                return steer_result(SteerOutcome.REFUSED, reason="attempt_unknown")
            if not await asyncio.to_thread(self._may_join, request.attempt_id, run.turn_id):
                return steer_result(SteerOutcome.REFUSED, reason="waits_for_final_message")
            # A first binding can arrive after this Turn froze its prompt, which then does not say who writes in such a room.
            # Refuse before admission so the normal queue starts a fresh Turn instead.
            if bot_im and not run.app_rooms:
                return steer_result(SteerOutcome.REFUSED, reason="prompt_without_app_rooms")
            message = await self._render_input(
                request.target_session_id, request.text, request.files, request.input_metadata
            )
        except Exception:
            logger.exception("Vibey could not prepare a steer for Session %s", request.target_session_id)
            return steer_result(SteerOutcome.REFUSED, reason="preparation_failed")

        async def admit() -> bool:
            from core.runtime_work import land_step, rearm_caught_cancellation

            step, cancelled = await land_step(asyncio.to_thread(self._commit_steer_admission, request, message_id))
            if cancelled:
                rearm_caught_cancellation()
            return step.result()

        async with run.steer_admission:
            if message_id in run.attempt_by_input or (
                run.agent is not None and await run.agent.steer(AgentInput(message_id, message), admit=admit, person=person)
            ):
                run.attempt_by_input[message_id] = request.attempt_id
                run.accepted_steers.add(request.attempt_id)
                return steer_result(SteerOutcome.ACCEPTED, turn_id=run.turn_id)
        return steer_result(SteerOutcome.REFUSED, reason="run_closed")

    def _commit_steer_admission(self, request: SteerRequest, message_id: str) -> bool:
        """Win against any outstanding negative receipt before exposing the input.

        The loop has reserved the queue slot. Persist the existing recovery
        fence under the same writer as demotion; a second read alone would
        still let a late negative strand the loop waiting for a missing row.
        """
        with self._engine.begin() as conn:
            reserve_write_lock(conn)
            leader = delivery_store.get_delivery(conn, message_id)
            if (
                not leader or leader["state"] != "steering"
                or leader["current_attempt_id"] != request.attempt_id
                or leader["session_id"] != request.target_session_id
                or leader["current_target_turn_id"] != request.expected_logical_turn_id
                or leader["current_expected_native_turn_id"] != request.expected_native_turn_id
            ):
                return False
            return bool(delivery_store.mark_attempt_receipt_batch(
                conn, leader_delivery_id=message_id, outcome="accepted",
                receipt={"details": {"turn_id": request.expected_logical_turn_id}},
            ))

    def reconciliation_steer_target(self, request: SteerReconcileRequest) -> ActiveSteerTarget:
        return ActiveSteerTarget(
            runtime_key="",
            logical_turn_id=request.expected_logical_turn_id,
            context=None,
            agent_request=None,
            agent=self,
        )

    async def reconcile_steer_attempt(self, request: SteerReconcileRequest, target: Any) -> SteerResult:
        """Evidence about a prior steer attempt, as the Codex and OpenCode reconcilers give it.

        A native id is published inside _held, after it installs the run and
        before it clears it on exit. Only that exit (or a previous instance),
        not absence from the adapter's set of calls, proves the run ended.
        """
        message_id, _, _ = await asyncio.to_thread(self._attempt_leader, request.attempt_id)
        if message_id is not None and await asyncio.to_thread(self._consumed, message_id):
            return steer_result(SteerOutcome.ACCEPTED, turn_id=request.expected_logical_turn_id)
        run = self._run_for(request.target_session_id, request.expected_logical_turn_id)
        if run is not None and run.native_turn_id == request.expected_native_turn_id:
            if request.attempt_id in run.accepted_steers:
                return steer_result(SteerOutcome.ACCEPTED, turn_id=run.turn_id)
            return steer_result(SteerOutcome.UNKNOWN, reason="turn_running")
        if request.attempt_id in self._steering:
            return steer_result(SteerOutcome.UNKNOWN, reason="in_progress")
        return steer_result(SteerOutcome.NOT_ACTIVE, reason="turn_ended")

    # --- one run ---------------------------------------------------------------

    async def _preflight(self, turn: _Run) -> HubModelRouter:
        """Resolve the route before the input is written; the run's first model call reuses it.

        A later attempt resolves again (C-6 item 3), for the model and processing tier the
        Session asks for by then (``_follow_session``); a Model Hub refusal there is kept on
        the Turn, so its failure shows the Hub's copy, as a refusal at preflight does.
        """
        from core.handlers.model_hub.native_refusal import NativeRefusal
        from modules.agents.model_hub import bind_launch, launch_refusal_copy, resolve_model_hub_launch

        request, session_id = turn.request, turn.session_id

        model = request.subagent_model or request.vibe_agent_model
        if not model:
            raise ValueError(f"{display_name_for_backend(BACKEND)} has no model selected.")
        context = request.context
        turn.route = _Route(
            model,
            request.subagent_reasoning_effort or request.vibe_agent_reasoning_effort,
            session_speed_for_context(context),
        )

        scope = f"{BACKEND}:{session_id}"

        async def resolve():
            route = turn.route
            try:
                # Every resolution names the Turn: the loop's later model calls run in their own tasks.
                launch = await resolve_model_hub_launch(
                    self.controller, BACKEND, route.model, process_scope=scope, context=context,
                    turn_id=turn.turn_id, speed=route.speed, reasoning_effort=route.reasoning_effort,
                )
            except Exception as error:
                turn.refusal = launch_refusal_copy(self.controller, error)
                turn.refusal_cause = error
                raise
            pending = launch.pending_first_bind
            bind_launch(context, replace(launch, pending_first_bind=None) if pending else launch)
            selection = budgeted(selection_from_hop(launch.to_hop_resolution()))
            selection = await self._native_search_recovery_route(turn, selection)
            if launch.native_responses_refusal is not None:
                selection = replace(selection, endpoint=replace(selection.endpoint, native_responses_refusal=launch.native_responses_refusal))
            if pending is None:
                return selection, None

            async def finish():
                # Complete only this resolution, after _accept_native_start. Never resolve a replacement hop.
                decision = await pending.finish()
                return replace(selection, endpoint=replace(
                    selection.endpoint, native_responses_grant=decision if isinstance(decision, str) else None,
                    native_responses_refusal=decision if isinstance(decision, NativeRefusal) else None,
                ))

            return selection, finish

        first, finish_first = await resolve()

        async def resolve_next() -> ModelSelection:
            await self._follow_session(turn)
            selection, finish = await resolve()
            return await finish() if finish else selection

        return HubModelRouter(resolve_next, self._providers, first=first, activate_first=finish_first)

    async def _follow_session(self, turn: _Run) -> None:
        """Before each model request after the Turn's first: take what the Session asks for now.

        A Session's model, reasoning effort, and speed can change while its Turn runs (the Web
        picker, ``vibe session update``), and the next request goes out on them. Only a Turn
        that dispatch resolved from the Session's row follows it, by dispatch's own rule over
        the row as it is now: a setting the row does not name is the one the Session inherits,
        and an explicit subagent model or effort is the request's own. The tool list, the
        hosted-tool declarations, and the system prompt stay the Turn's (``_prepare_prompt``).
        """
        request, route = turn.request, turn.route
        target = (request.context.platform_specific or {}).get("agent_session_target")
        if route is None or not isinstance(target, dict) or str(target.get("id") or "") != turn.session_id:
            return
        try:
            row = await asyncio.to_thread(self._session_route_settings, turn.session_id, request.vibe_agent_id)
        except Exception:
            # Following is an addition to the Turn, never a reason to fail it: it keeps what it has.
            logger.warning("Vibey could not read the settings of Session %s", turn.session_id, exc_info=True)
            return
        if row is None:
            return
        model, reasoning_effort, _ = session_model_settings(
            row,
            fallback_model=row.get("inherited_model", request.vibe_agent_inherited_model),
            fallback_reasoning_effort=request.vibe_agent_inherited_reasoning_effort,
        )
        current = _Route(
            # A Session that names no model cannot run; the Turn keeps the one it has.
            route.model if request.subagent_model else str(model or "").strip() or route.model,
            route.reasoning_effort if request.subagent_reasoning_effort else reasoning_effort,
            session_speed(row["metadata"]),
        )
        if current == route:
            return
        logger.info(
            "Vibey turn %s follows its Session: model %s -> %s, effort %s -> %s, speed %s -> %s",
            turn.turn_id, route.model, current.model, route.reasoning_effort, current.reasoning_effort,
            route.speed or "standard", current.speed or "standard",
        )
        turn.route = current
        if turn.agent is not None:
            # The request's capability filter still decides whether the hop takes it (``Agent._built``).
            turn.agent.reasoning_effort = current.reasoning_effort

    def _session_route_settings(self, session_id: str, agent_id: str | None) -> Optional[dict[str, Any]]:
        with self._engine.connect() as conn:
            row = session_route_settings(conn, session_id)
            if row is not None and not row["model"]:
                # The Session can rebind within Vibey while this Turn runs. A
                # name-only legacy binding also takes priority over dispatch.
                if row["agent_id"]:
                    binding = agents.c.id == row["agent_id"]
                elif row["agent_name"]:
                    from core.vibe_agents import normalize_agent_name

                    binding = agents.c.normalized_name == normalize_agent_name(row["agent_name"])
                elif agent_id:
                    binding = agents.c.id == agent_id
                else:
                    return row
                current = conn.execute(select(agents.c.model).where(binding)).first()
                if current is not None:
                    row["inherited_model"] = current.model
            return row

    async def _native_search_recovery_route(self, turn: _Run, selection: ModelSelection) -> ModelSelection:
        """Derive a per-tool route from this Turn's immutable committed response facts."""
        native = {
            tool for tool, route in selection.endpoint.hosted_tools.items()
            if tool in SEARCH_TOOLS and route.mode == "native"
        }
        runtime = getattr(self.controller, "model_hub_runtime", None)
        candidate = getattr(runtime, "has_proxied_hosted_candidate", None)
        if not native or not callable(candidate):
            return selection
        rows = await self.store.load_turn_response_metadata(turn.session_id, turn.turn_id)
        counts, previously_proxied = turn_recovery_facts(rows)
        # The current immutable hop also covers retries before a response commits
        # (503/no output, pin re-resolution, overflow relief). Do not lose an early
        # switch when the loop replaces its latest attempt with an uncommitted one.
        current = getattr(turn.router, "current", None)
        previously_proxied.update(
            tool for tool, route in getattr(getattr(current, "endpoint", None), "hosted_tools", {}).items()
            if route.mode == "proxy" and route.route_switch == "native_interrupted"
        )
        just_interrupted = interrupted_native_searches(getattr(turn.agent, "last_attempt_response", None))
        last_retry = self._last_permitted_auto_retry(turn)
        switched = {
            tool for tool in native
            if candidate(turn.turn_id, tool) and (
                tool in previously_proxied
                or should_switch(counts[tool], last_permitted_retry=last_retry and tool in just_interrupted)
            )
        }
        return self._with_native_search_proxy_routes(selection, switched) if switched else selection

    async def _native_search_switch_available(self, turn: _Run) -> bool:
        """A reserve is for this just-failed native call, at most once per episode."""
        if turn.continuations > _MAX_AUTO_CONTINUATIONS:
            return False
        just_interrupted = interrupted_native_searches(getattr(turn.agent, "last_attempt_response", None))
        if not just_interrupted:
            return False
        runtime = getattr(self.controller, "model_hub_runtime", None)
        candidate = getattr(runtime, "has_proxied_hosted_candidate", None)
        current = getattr(getattr(turn, "router", None), "current", None)
        routes = getattr(getattr(current, "endpoint", None), "hosted_tools", {})
        return bool(callable(candidate) and any(
            tool in routes and routes[tool].mode == "native" and candidate(turn.turn_id, tool)
            for tool in just_interrupted
        ))

    @staticmethod
    def _with_native_search_proxy_routes(selection: ModelSelection, switched: set[str]) -> ModelSelection:
        hosted = {
            tool: replace(
                route,
                mode="proxy",
                replay=False,
                declaration=None,
                include=(),
                route_switch="native_interrupted",
            ) if tool in switched else route
            for tool, route in selection.endpoint.hosted_tools.items()
        }
        return replace(selection, endpoint=replace(selection.endpoint, hosted_tools=hosted))

    @staticmethod
    def _last_permitted_auto_retry(turn: _Run) -> bool:
        """Whether this continuation is the last retry the existing budget admits."""

        if turn.continuation_started_at is None:
            return False
        policy = turn.agent.retry if turn.agent is not None else RetryPolicy()
        if turn.continuations >= _MAX_AUTO_CONTINUATIONS:
            return True
        elapsed = time.monotonic() - turn.continuation_started_at
        backoff = min(policy.max_delay_s, policy.initial_delay_s * 2**turn.continuations)
        return elapsed + backoff >= policy.max_elapsed_s

    def _session_app_flags(self, session_id: str) -> tuple[bool, bool]:
        app_rooms = has_bound_room(self._engine, session_id)
        if bot_handle_for_session_id(session_id) is not None:
            return app_rooms, True
        try:
            with self._engine.connect() as conn:
                return app_rooms, is_bot_session(conn, session_id)
        except Exception:
            return app_rooms, False

    def _start_agent(
        self,
        turn: _Run,
        cwd: str,
        environment: Mapping[str, str],
        *,
        speaks_by_send: bool = False,
        speaks_in_apps: bool | None = None,
    ) -> None:
        hooks = self.controller.model_hub_runtime.local_source_filter_hooks(turn.turn_id)
        turn.source_filter = filters_jobs(hooks)
        turn.agent = self._build_agent(
            turn.request, turn.session_id, turn.router, cwd, environment,
            source_filter_hooks=hooks, speaks_by_send=speaks_by_send, speaks_in_apps=speaks_in_apps,
        )
        turn.cwd = cwd

    def _reads_slips(self, turn_id: str, system: Any) -> bool:
        from core.speaking_texts import asks_for_a_slip

        with self._engine.begin() as conn:
            return turn_speech.keep_slip(conn, turn_id, asks_for_a_slip(str(system)))

    def _whose_turn(self, run: _Run) -> Mapping[str, Any] | None:
        """The rights its commands have, for what it writes to be read later. None is the owner's. From the record alone: their
        whole environment (``_turn_environment``) looks at the disk, which can stall, and the end of a Turn waits for this."""
        from core.caller_context import caller_context_from_platform_payload, caller_resource_user_context

        context = run.request.context
        return caller_resource_user_context(caller_context_from_platform_payload(
            getattr(context, "platform_specific", None), message=context, fallback_platform=getattr(self.config, "platform", None)))

    def _wake_whoever_waits(self) -> None:
        """At once, and not at the next round of the supervisor."""
        from core.runtime_work import RuntimeWorkLane

        if callable(notify := getattr(getattr(self.controller, "runtime_work_supervisor", None), "notify", None)):
            notify(RuntimeWorkLane.MATTER_NEWS)

    async def _take_beside(self, run: _Run, message: AssistantMessage) -> None:
        """What the slip in a text that does not end the Turn says of the matters in hand counts at once."""
        from core.closing_slip import read

        if (facts := read(self._display_with_citations(message, final=False)[0]).facts).get("matters"):
            await asyncio.to_thread(self._hold_beside, run, facts)

    def _hold_beside(self, run: _Run, facts: Mapping[str, Any]) -> None:
        from core import closing_slip

        try:
            with self._engine.begin() as conn:
                reserve_write_lock(conn)
                closing_slip.beside(conn, run.session_id, run.turn_id, facts, datetime.now(timezone.utc), authority=self._whose_turn(run))
            self._wake_whoever_waits()
        except Exception:
            logger.warning("What Turn=%s has in hand was left for its end", run.turn_id, exc_info=True)

    async def _for_people(self, session_id: str, body: str, message: AssistantMessage, *, final: bool) -> str:
        """``core.closing_slip``: what is shown never ends with a slip. The row was written by the same rule."""
        from core.closing_slip import for_people
        from storage.agent_transcript import render_text

        silent = "{" in body and "<silent" in render_text(message).lower()
        return await asyncio.to_thread(for_people, self._engine, session_id, body, final=final, silent=silent) if "{" in body else body

    def _bring_back(self, run: _Run, message: AssistantMessage) -> tuple[str, str] | None:
        """``core.closing_slip``: the line for words that reached nobody, and for what it would wait for in vain. A fault here never costs the Turn its end."""
        from core import closing_slip
        from storage.agent_transcript import render_text

        try:
            said = render_text(message)
            session_id, turn_id = run.session_id, run.turn_id
            with self._engine.connect() as conn:  # Nearly always it was told: no Turn takes the writer's lock for that.
                words = closing_slip.words_left(conn, session_id, said, slip=run.slip)
                gone = (bool(words) or run.slip) and closing_slip.to_be_asked(conn, turn_id, len(words))[0]  # Also behind a bare slip: he waits.
                plans, unread = closing_slip.waits_of(conn, session_id, turn_id, said) if run.slip else ({}, False)
            if not (gone or plans or unread):
                return None
            with self._engine.begin() as conn:
                reserve_write_lock(conn)
                refused = closing_slip.refused(conn, session_id, turn_id, plans, unread, datetime.now(timezone.utc), authority=self._whose_turn(run)) if plans or unread else None
                return closing_slip.bring_back(conn, session_id, turn_id, len(words) if gone else None, refused=refused)
        except Exception:
            logger.warning("The closing net of Turn=%s was left out", run.turn_id, exc_info=True)
            return None

    def _broken_off(self, run: _Run, message: AssistantMessage, shows_finals: bool) -> tuple[str, str] | None:
        """``core.closing_slip.broken_off``, where nobody has seen a word of this Turn. A fault here leaves the end as it is."""
        from core import closing_slip

        if shows_finals and has_reply(message):
            return None
        try:
            with self._engine.begin() as conn:
                reserve_write_lock(conn)
                line = closing_slip.broken_off(conn, run.session_id, run.turn_id, shows_texts=shows_finals)
        except Exception:
            logger.warning("Turn=%s was not told that its answer was broken off", run.turn_id, exc_info=True)
            return None
        if line is not None:
            logger.warning("Vibey answer broken off for safety, the Turn goes on once: session=%s turn=%s diagnostic=%s",
                           run.session_id, run.turn_id, _loggable(message.error_message or message.stop_reason))
        return line

    def _build_agent(
        self,
        request: AgentRequest,
        session_id: str,
        router: HubModelRouter,
        cwd: str,
        environment: Mapping[str, str],
        *,
        source_filter_hooks: LocalFilter | None = None,
        speaks_by_send: bool = False,
        speaks_in_apps: bool | None = None,
    ) -> Agent:
        """Production construction shared with detached previews; this does not register or start a Turn.

        _prepare_prompt binds the system and frozen declarations together before use.
        """
        suite = self._tools()

        async def discard_blank_final() -> bool:
            turn_id = (request.context.platform_specific or {}).get("turn_token")
            return bool(turn_id) and await turn_owes_direct_reply(request.context, self._engine, turn_id)

        async def closing(message: AssistantMessage) -> Optional[AgentInput]:
            run = self._run_for(session_id, (request.context.platform_specific or {}).get("turn_token"))
            if run is None or run.stop_requested:
                return None
            if message.stop_reason == "safety":
                line = await asyncio.to_thread(self._broken_off, run, message, not speaks_by_send)
            elif speaks_by_send and message.stop_reason in {"stop", "tool_use"}:
                line = await asyncio.to_thread(self._bring_back, run, message)
            else:
                return None
            if line is None:
                return None
            return AgentInput(line[0], UserMessage(content=(TextBlock(line[1]),)))

        agent = Agent(
            session_id=session_id,
            discard_blank_final=None if speaks_by_send else discard_blank_final,
            steer_ready=lambda mid: self.store.input_ready(session_id, mid),
            closing=closing,
            speaks_by_send=speaks_by_send,
            speaks_in_apps=(
                speaks_in_apps
                if speaks_in_apps is not None
                else bot_handle_for_session_id(session_id) is not None
            ),
            models=router,
            tools=(),
            hooks=(),
            store=self.store,
            jobs=suite.jobs,
            cwd=cwd,
            env=environment,
            reasoning_effort=request.subagent_reasoning_effort or request.vibe_agent_reasoning_effort,
            # The route decides the output (``budgeted``): no Agent-wide cap below it.
            max_tokens=_NO_OUTPUT_CAP,
            context=ContextConfig(
                host=self.context_host,
                scratch_dir=str(self._state_dir / "scratch" / session_id),
                checkpoint_dir=str(self._state_dir / "checkpoints" / session_id),
                checkpoint_store=None if (self._state_dir.parent / "disable-checkpoint-work").exists() else self._transcript,
                service_stopping=lambda: getattr(self.controller, "shutdown_requested", False) is True,
            ),
        )
        # Job-backed tools receive the loop's tracking wrapper, so Stop kills foreground commands.
        tools = mark_skill_loads(filter_local_tools(
            (
                *hosted_tools(router, self._gateway_client, speaks_by_send=speaks_by_send),
                *suite.create_tools(agent.jobs, self.media.image_sink(session_id)),
            ), source_filter_hooks, lambda key, **values: i18n_t(key, self._language(), **values),
        ))
        agent.set_tools(tools)
        return agent

    async def _prepare_prompt(
        self, agent: Agent, request: AgentRequest, router: HubModelRouter,
        folder: _FolderInputs, *, builtin_agent: bool, persist: bool = True, speaks_by_send: bool = False, app_rooms: bool = False,
    ) -> _PreparedPrompt:
        """Read, compare and publish optional prefix state off the loop, once per Turn."""
        # Preview uses the same carry-aware prefix decisions without publishing a capsule.
        runtime = (await self.store.load_for_run(agent.session_id) if persist
                   else await self.store.load_for_preview(agent.session_id))
        entries = runtime.entries
        endpoint = router.preflight.endpoint

        def prepare():
            candidate = candidate_prefix(
                tuple(agent.tools), endpoint, folder.sections, folder.files, builtin_agent=builtin_agent,
                rg=folder.rg, catalog=folder.catalog if persist else None, folder_key=folder.key, reuse=folder.reuse,
                speaks_by_send=speaks_by_send, app_rooms=app_rooms,
            )
            previous = self.prompt_snapshots.load(agent.session_id)
            prefix = previous.snapshot.prefix if previous is not None else candidate
            probe = ModelRequest(endpoint=endpoint, system=prefix.system, tools=prefix.tools, messages=(), max_tokens=1)
            now = agent.context.clock()
            decision = decide(
                previous, candidate, now=now,
                route=route_identity(endpoint, agent=request.vibe_agent_id or "", model=request.subagent_model or request.vibe_agent_model or "",
                                     effort=request.subagent_reasoning_effort or request.vibe_agent_reasoning_effort or ""),
                checkpoint_seq=max((entry.context_seq for entry in entries if entry.kind == "compaction"), default=0),
                cold=cache_cold(
                    probe, entries, now=now,
                    last_model_at=runtime.response_clocks if runtime is not None else None,
                ),
            )
            if folder.reuse and previous and previous.pending and decision.reason is None:
                # We did not observe the files reverting. Keep their edit deadlines.
                pending = tuple(item for item in previous.pending if item.component.startswith("file:"))
                kept = {item.component for item in decision.state.pending}
                decision = replace(decision, state=replace(decision.state, pending=decision.state.pending + tuple(
                    item for item in pending if item.component not in kept
                )))
            if persist and decision.state != previous:
                publish = decision.reason is not None or previous is None or decision.state.snapshot != previous.snapshot
                if not self.prompt_snapshots.save(agent.session_id, decision.state, snapshot=publish):
                    # Without a durable first-seen time, retaining a warm prefix could
                    # reset a tier-2 deadline forever. Lose the optimization, not freshness.
                    failed = decision
                    decision = decide(None, candidate, now=now, route=failed.state.snapshot.route,
                                      checkpoint_seq=failed.state.observed_checkpoint_seq, cold=False)
                    decision = replace(decision, reason="persistence_failure", detected=failed.detected,
                                       applied=failed.applied or failed.state.pending)
            if persist and (decision.detected or decision.reason):
                self._record_prompt_events(request, agent.session_id, decision, now)
            return decision, candidate

        decision, candidate = await to_thread_joined(prepare)
        state = decision.state
        agent.cache_causes = (({"kind": "prompt_applied", "reason": decision.reason},) if decision.reason else ())
        agent.prompt_pending = bool(state.pending)
        agent.prompt_notice = state.notice != "current"
        agent.system = state.snapshot.prefix.system
        agent.set_tools(frozen_tools(state.snapshot.prefix.tools, agent.tools))
        router.prefix_declarations = (route_identity(endpoint), state.snapshot.prefix.hosted)
        return _PreparedPrompt(state, candidate)

    def _record_prompt_events(self, request: AgentRequest, session_id: str, decision, now: float) -> None:
        """Worker-only diagnostics: a failed metrics write cannot fail a Turn."""
        from dataclasses import asdict
        from storage import agent_events_service

        events = []
        if decision.detected:
            events.append(("prompt.pending", {"components": [asdict(item) for item in decision.detected]}))
        if decision.reason:
            events.append(("prompt.applied", {
                "reason": decision.reason,
                "components": [{**asdict(item), "wait_s": max(0, now - item.pending_since)} for item in decision.applied],
            }))
        try:
            with self._engine.begin() as conn:
                scope_id = conn.execute(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == session_id)).scalar()
                for event_type, data in events:
                    agent_events_service.append(
                        conn, scope_id=scope_id, session_id=session_id, platform=request.context.platform or "avibe",
                        event_type=event_type, content={"version": 1, "at": now, **data}, visibility="trace",
                        backend=BACKEND, agent_name=getattr(request, "vibe_agent_name", None),
                        turn_id=(request.context.platform_specific or {}).get("turn_token"),
                    )
        except Exception:
            logger.warning("Could not record optional prompt metrics for Session %s", session_id)

    async def preview_request(
        self, session_id: str, request: AgentRequest, *, context_seq: int | None = None,
    ) -> RequestPreview:
        """Reconstruct from current configuration without binding a runtime, consuming input, or activating supply."""
        agent, router, _ = await self._preview_prompt(session_id, request)
        return await agent.dry_tick(
            selected=router.prompt_route(router.preflight), context_seq=context_seq, gateway=True, media_loader=self.media,
        )

    async def list_system_blocks(self, session_id: str, *, language: str | None = None) -> SystemBlocks:
        """Internal only. Like preview_request, the caller must establish Owner authority."""
        from core.handlers.request_preview import build_preview_request
        from core.internal_server import _build_session_context

        context = await asyncio.to_thread(_build_session_context, session_id)
        request = await asyncio.to_thread(build_preview_request, self.controller, context)
        _, _, prepared = await self._preview_prompt(session_id, request)
        snapshot = prepared.state.snapshot
        prefix = snapshot.prefix
        blocks = await asyncio.to_thread(split_system, prefix, language or self._language())
        return SystemBlocks(blocks, prepared.candidate, prefix, snapshot.route)

    async def _preview_prompt(
        self, session_id: str, request: AgentRequest,
    ) -> tuple[Agent, HubModelRouter, _PreparedPrompt]:
        model = request.subagent_model or request.vibe_agent_model
        if not model:
            raise ValueError("request_preview_model_unset")
        launch = await self.controller.model_hub_runtime.describe_vibey_request(
            model, reasoning_effort=request.subagent_reasoning_effort or request.vibe_agent_reasoning_effort,
        )
        selected = budgeted(selection_from_hop(launch.to_hop_resolution()))

        async def no_resolve() -> ModelSelection:
            raise RuntimeError("A preview must not resolve a model route")

        router = HubModelRouter(no_resolve, self._providers, first=selected)
        cwd = request.working_path
        def preview_policy():
            tid = (request.context.platform_specific or {}).get('turn_token')
            with self._engine.connect() as conn:
                return (
                    turn_speech.marked(conn, tid)
                    if tid
                    else turn_speech.speaks_in_snapshot(turn_speech.snapshot(conn, session_id, BACKEND))
                )

        speaks_by_send = await asyncio.to_thread(preview_policy)
        folder = await self._prompt_inputs(
            request, session_id, cwd, model=selected.endpoint.model_id, speaks_by_send=speaks_by_send, preview=True,
        )
        builtin_agent = await asyncio.to_thread(self._is_builtin_agent, request)
        app_rooms, speaks_in_apps = await asyncio.to_thread(self._session_app_flags, session_id)
        agent = self._build_agent(
            request, session_id, router, cwd, folder.environment,
            speaks_by_send=speaks_by_send, speaks_in_apps=speaks_in_apps,
        )
        prepared = await self._prepare_prompt(
            agent, request, router, folder, builtin_agent=builtin_agent, persist=False, speaks_by_send=speaks_by_send,
            app_rooms=app_rooms,
        )
        return agent, router, prepared

    async def _on_event(self, run: _Run, event: AgentEvent) -> None:
        if isinstance(event, MessageCommitted):
            # Store callbacks run in the producer, potentially several responses
            # ahead of this bounded event consumer. Bind tool ids here, in event
            # order, so a later response reusing an id cannot steal an earlier
            # ToolStarted/ToolFinished (or its compatibility trace).
            message = run.responses.get(event.message_id)
            broke_off = message is not None and message.stop_reason in ("error", "aborted") and not message.tool_calls
            half = False
            if broke_off:
                display = continued_display(message, await self._interrupted_prefix(run, event.message_id))
                half = bool(self._committed_display(display, final=False).strip())
            if half or not broke_off:
                await self._release_half(run)
            if message is not None:
                run.tool_calls.update({call.id: call for call in message.tool_calls})
                run.tool_responses.update({call.id: event.message_id for call in message.tool_calls})
                refusal_notice = getattr(message, "refusal_notice", None)
                if refusal_notice is not None and not (event.final and _terminal_refusal_notice(message) is not None):
                    await self._emit_refusal_notice(run, event.message_id, refusal_notice)
            # A response's native hosted calls show before the text that reads their results.
            await self._emit_native_hosted(run, event.message_id)
            await self.controller.message_dispatcher.publish_tool_projection(
                run.request.context, event.message_id, unhosted_only=True,
            )
            if event.final:
                # Delivered at the end of the run, which decides how the Turn settles.
                run.final_row = event.message_id
            elif event.superseded:
                if not run.request.context.platform_specific.get('speaks_by_send'):
                    await self._emit_reply(run, event.message_id)
            elif broke_off:
                run.half = event.message_id if half else run.half
            else:
                await self._emit_narration(run, event.message_id)
            if run.slip and message is not None and not event.final and not broke_off:
                await self._take_beside(run, message)  # Once it is shown: what he reads does not wait for a busy database.
        elif isinstance(event, InputsSent):
            if event.message_ids != run.sent_inputs:
                run.sent_inputs = event.message_ids
                flags = run.request.context.platform_specific or {}
                if (run.kept_prefix or flags.get("vibey_resume")) and not flags.get("speaks_by_send"):
                    await self._show_superseded_prefix(run, event.message_ids)
                await inputs_went_out(self._engine, event.message_ids, event.at)
        elif isinstance(event, ToolStarted):
            started_iso = event.started_at or datetime.now(timezone.utc).isoformat()
            run.tool_started[event.tool_call_id] = (time.monotonic(), started_iso)
            await self._emit_tool_started(run, event)
            response_id = run.tool_responses.get(event.tool_call_id)
            if response_id:
                response_msg = run.responses.get(response_id)
                persist_start = (
                    response_msg is not None
                    and response_msg.stop_reason in ("error", "aborted")
                    and not event.started_at_committed
                )
                if persist_start:
                    await self.controller.message_dispatcher.publish_tool_projection(
                        run.request.context, response_id, call_id=event.tool_call_id,
                        facts={"started_at": started_iso}, unhosted_only=True,
                    )
                else:
                    await self.controller.message_dispatcher.publish_tool_projection(
                        run.request.context, response_id, call_id=event.tool_call_id,
                        live_facts={"started_at": started_iso}, unhosted_only=True,
                    )
        elif isinstance(event, ToolFinished):
            call = run.tool_calls.get(event.tool_call_id)
            started = run.tool_started.pop(event.tool_call_id, None)
            started_mono, started_iso = started if started is not None else (None, None)
            duration = int((time.monotonic() - started_mono) * 1000) if started_mono is not None else None
            response_id = run.tool_responses.get(event.tool_call_id)
            is_hosted = call is not None and call.name in HOSTED_RESULT_TOOLS
            if event.display_facts_committed:
                if is_hosted:
                    await self._emit_proxy_hosted(run, event, duration=duration)
                elif response_id:
                    await self.controller.message_dispatcher.publish_tool_projection(
                        run.request.context, response_id, call_id=event.tool_call_id,
                    )
            else:
                fallback_facts: dict[str, Any] = {
                    "duration_ms": duration,
                    "ended_at": datetime.now(timezone.utc).isoformat(),
                }
                if started_iso is not None:
                    fallback_facts["started_at"] = started_iso
                if is_hosted:
                    await self._emit_proxy_hosted(run, event, duration=duration, extra_facts=fallback_facts)
                elif response_id:
                    await self.controller.message_dispatcher.publish_tool_projection(
                        run.request.context, response_id, call_id=event.tool_call_id,
                        facts=fallback_facts, publish=True,
                    )
        elif isinstance(event, AgentError):
            run.errors.append(event)
        elif isinstance(event, RunEnded):
            run.reason, run.cause = event.reason, event.cause
            run.overflow_relieved = bool(getattr(event, "overflow_relieved", False))
            if event.refusal_notice is not None and not self._service_stopping(run):
                decision_row_id, refusal_notice = event.refusal_notice
                await self._emit_refusal_notice(run, decision_row_id, refusal_notice)
        elif isinstance(event, CompactionFinished):
            # Silent (C-9 section 10); the session's occupancy snapshot drops with the context.
            self._note_total(run, event.tokens_after_estimate)
        elif isinstance(event, CompactionFailed):
            # Silent to the user too (C-9 section 10); the log keeps why, a refusal's category included.
            logger.warning(
                "Vibey compaction failed: session=%s turn=%s reason=%s error=%s",
                run.session_id,
                run.turn_id,
                event.reason,
                _loggable(event.error),
            )

    async def _settle(self, run: _Run) -> None:
        """Settle the Turn from the run's outcome (loop-control.md section 6).

        A committed final row is the Turn's outcome and result text, and it always
        settles through the result path, which writes that row's display and type as
        for the other backends; there is no separate failure notice for it. The row's
        own outcome is ``final_outcome`` (the rule its type was committed by); the live
        run adds only the failures it alone can observe after the commit. A Stop that
        arrives after the final row committed loses the race, as it does for the Codex
        backend.
        """
        run.settled = True
        request, context = run.request, run.request.context
        if run.came_back and not run.final_row:
            logger.warning("Nothing came of the line for lost words: Turn=%s reason=%s kind=%s", run.turn_id, run.reason, run.cause and run.cause.kind)
            await self._take_committed_final(run)
        reason = run.reason or "error"
        # The failure is the error that decided the outcome, never a diagnostic, whose text is only a fallback
        # detail. Model Hub records it against the route only when the served source produced it (C-6).
        cause = run.cause
        kind = cause.kind if cause is not None else None
        final = run.responses.get(run.final_row) if run.final_row else None
        # A run that completed on an answer its provider cut has no error: the answer names why (``SAFETY``, ``PROHIBITED_CONTENT``).
        why = final and (final.error_message or (f"Model stopped with {final.stop_reason}." if final.stop_reason in _EXPLAINED_STOPS else None))
        diagnostic = cause.message if cause is not None else why or (run.errors[0].message if run.errors else reason)
        origin = cause.origin if cause is not None else None
        source = cause is not None and cause.origin == "source"
        if run.came_back:
            reason, kind = "completed", None
        if context.platform_specific.get('speaks_by_send') and (final or run.came_back or not run.stop_requested):
            lost = self._connection_broke(run, kind)
            await self._release_half(run, ended=True)
            if final and run.stop_requested and reason == 'aborted':
                reason = 'completed'
            quiet_refusal = _is_quiet_refusal(final) if not run.came_back else False
            explained = (
                final.stop_reason
                if final and not run.came_back and not quiet_refusal and final.stop_reason in _EXPLAINED_STOPS
                else None
            )
            if reason not in _COMPLETED or explained:
                kind = kind or explained
                self._log_failure(run, reason, kind, origin, diagnostic)
                terminal_notice = _terminal_refusal_notice(final) if not run.came_back else None
                notice_copy = refusal_notice_text(terminal_notice, self._language()) if terminal_notice is not None else None
                return await self._fail(request, kind, diagnostic, reason=reason, refusal=run.refusal or notice_copy,
                                        source=source, lost=lost, cause=run.refusal_cause if run.refusal else None,
                                        overflow_relieved=run.overflow_relieved)
            if quiet_refusal and run.final_row and getattr(final, "refusal_notice", None) is not None:
                await self._emit_refusal_notice(run, run.final_row, final.refusal_notice)
            output = terminal_output_for(request)
            if run.slip and run.final_row and not quiet_refusal:  # It is taken where the Turn of every program ends (``core.closing_slip``).
                from core.closing_slip import SAID
                from storage.agent_transcript import render_text

                output = replace(output, metadata={**output.metadata, SAID: render_text(final) if final else ''})
            if run.came_back or context.platform_specific.get('vibey_resume'):  # Only the record knows what came before a restart.
                from core.closing_slip import CAME_BACK

                output = replace(output, metadata={**output.metadata, CAME_BACK: True})
            return await self.emit_result_message(context, '', subtype='success', started_at=request.started_at,
                                                  request=request, output=output)
        if final is not None:
            if run.stop_requested and reason == "aborted":
                reason = "completed"
            run_failed_after_commit = reason not in _COMPLETED
            quiet_refusal = _is_quiet_refusal(final)
            if quiet_refusal and not run_failed_after_commit and run.final_row and getattr(final, "refusal_notice", None) is not None:
                await self._emit_refusal_notice(run, run.final_row, final.refusal_notice)
            # Whether the final replies is the run's decision, committed with its row (``final_outcome``).
            replied = True if quiet_refusal else run.replied.get(run.final_row)
            failed = final_outcome(final, replied=replied) == "failed" or run_failed_after_commit
            if failed:
                self._log_failure(run, reason, kind, origin, diagnostic)
            prefix = await self._interrupted_prefix(run, run.final_row) if not quiet_refusal else ""
            display = continued_display(final, prefix)
            body, citations = self._display_with_citations(display, final=True, replied=bool(replied))
            if not prefix and run.committed_display is not None and citations is None:
                body = run.committed_display
            body = await self._for_people(run.session_id, body, final, final=True)
            if failed and not body.strip():
                # A silent final whose run failed after the commit: like a final without text
                # of its own (``_display_source``), its row carries the explanation.
                body = await self._failure_copy(
                    context, kind or (final.stop_reason if final.stop_reason in _EXPLAINED_STOPS else "empty_response"), reason,
                    overflow_relieved=run.overflow_relieved,
                )
            if failed and source:
                await self.record_model_hub_native_failure(
                    context, diagnostic or (kind or "failed final"), error_kind=_hub_error_kind(kind)
                )
            if prefix and display is final:
                body = join_continuation(prefix, body) if body.strip() else prefix
            if body.strip():
                # The same result path as the other backends; the row is already the message.
                output = replace(terminal_output_for(request), persisted_row_id=run.final_row)
                terminal_error: Optional[str] = None
                if failed:
                    error_kind = kind or (final.stop_reason if final.stop_reason in _EXPLAINED_STOPS else None)
                    if error_kind:
                        output = replace(output, metadata={**output.metadata, "error_kind": error_kind})
                    # Record the concise localized reason, never a possibly multi-KB partial/full reply body.
                    terminal_notice = _terminal_refusal_notice(final)
                    if terminal_notice is not None:
                        terminal_error = refusal_notice_text(terminal_notice, self._language())
                    elif run.committed_display and error_kind == "refusal" and not has_reply(final):
                        terminal_error = run.committed_display
                    else:
                        terminal_error = sender_text(error_kind, await self._failure_copy(
                            context, error_kind, reason, overflow_relieved=run.overflow_relieved
                        ), self._language())
                await self.emit_result_message(
                    context,
                    body,
                    subtype="error" if failed else "success",
                    started_at=request.started_at,
                    request=request,
                    output=output,
                    citations=citations,
                    terminal_error=terminal_error,
                )
            else:
                # A reply the model chose to keep silent: the Turn's end with no reply of
                # its own; any earlier reply in the Turn was already delivered as one.
                output = terminal_output_for(request)
                output = replace(output, metadata={**output.metadata, 'intentional_silence': True})
                await emit_output(self.controller, context, TurnEnd(output=output))
            return
        by_design = reason in _COMPLETED and kind is None
        lost = self._connection_broke(run, kind)
        prefix = await self._interrupted_prefix(run)
        if prefix:
            half_id, run.half = run.half, None
            partial = run.responses.get(half_id) if half_id else None
            tail = ""
            if partial is not None and not by_design and not run.stop_requested:
                combined = self._interrupted_text(continued_display(partial, prefix))
                tail = combined[len(prefix):]
                prefix = combined
            output = MessageOutput(
                completes_turn=False, completes_run=False, idempotency_key=f"interrupted:{run.turn_id}",
            )
            try:
                if routed_delivery_context(context).platform == "avibe":
                    if tail.strip():
                        # The Turn owner uses the actual interim row as proof of what the chat received.
                        output = replace(output, persisted_row_id=half_id)
                    await emit_output(self.controller, context, Narration(prefix, unfinished=True, output=output))
                else:
                    receipt = await emit_output(self.controller, context, Reply(prefix, output=output))
                    if (receipt.delivered and not (context.platform_specific or {}).get("suppress_delivery")
                            and partial is not None and tail.strip()):
                        await self._transcript.append_delivered_stream_tail(
                            run.session_id, run.turn_id, partial.origin, tail,
                        )
            except Exception:
                logger.exception("Vibey could not show the unfinished reply for Turn %s", run.turn_id)
        else:
            await self._release_half(run, ended=not by_design)
        if run.stop_requested and reason == "aborted":
            # The stop receipt IM shows, as for the other backends.
            await self._remove_ack_reaction(request, terminal_emoji=STOPPED_REACTION_EMOJI)
            output = terminal_output_for(request)
            read = {delivery_store.READ_THROUGH_KEY: run.agent.read_through} if run.agent is not None else {}
            await emit_output(
                self.controller,
                context,
                TurnEnd(
                    outcome=TurnOutcome.STOPPED, silent=True, output=replace(output, metadata={**output.metadata, **read}),
                ),
            )
            return
        if by_design:
            # The run ended without a final reply by design (a terminating tool, a hook end).
            await emit_output(self.controller, context, TurnEnd(silent=True, output=terminal_output_for(request)))
            return
        self._log_failure(run, reason, kind, origin, diagnostic)
        await self._fail(
            request, kind, diagnostic, reason=reason, refusal=run.refusal, source=source, lost=lost,
            cause=run.refusal_cause if run.refusal else None, overflow_relieved=run.overflow_relieved,
        )

    @staticmethod
    def _connection_broke(run: _Run, kind: Optional[str]) -> bool:
        """Whether a connection that stood broke at the end, or fell silent. One never reached did not break."""
        if kind != "network":
            return kind in _BROKEN_CONNECTION
        half = run.responses.get(run.half) if run.half else None
        return (
            half is not None and half.error_kind in _BROKEN_CONNECTION
            or run.agent is not None and run.agent.last_attempt_response is not None
        )

    @staticmethod
    def _log_failure(
        run: _Run, reason: str, kind: Optional[str], origin: Optional[str], diagnostic: str
    ) -> None:
        """One WARNING for a failed run, so a failed Turn can be diagnosed from the log: its kind, who produced it,
        the hop that served the last response, and the diagnostic, which is never display copy (``errors.py``)."""
        served = next((message.origin for message in reversed(run.responses.values())), None)
        logger.warning(
            "Vibey run failed: session=%s turn=%s reason=%s kind=%s origin=%s served=%s diagnostic=%s",
            run.session_id,
            run.turn_id,
            reason,
            kind or "-",
            origin or "-",
            _loggable(f"{served.provider}/{served.api}/{served.model}", _LOGGED_HOP_CHARS) if served else "-",
            _loggable(diagnostic or ""),
        )

    async def _continuing_input(self, run: _Run) -> Optional[AgentInput]:
        """The input that continues a Turn whose run ended by design with inputs it accepted.

        An accepted steer belongs to the Turn that accepted it. A run that a terminating
        tool or a hook ``end`` closed before draining its queue therefore runs again for
        them: the earlier ones enter the context, the last starts the next run. A
        stopped or failed run continues nothing (``_admit_returned_inputs``), and with
        such an input a Stop that arrives here still stops the Turn: only one that
        leaves nothing unanswered completes.
        """
        if run.reason not in _COMPLETED:
            return None
        pending = await run.agent.take_pending_inputs()
        # Release only a trailing run of reservations. Once any receipt wins,
        # its predecessors must come with it, in admission order. Reconcile
        # those exact accepted attempts, never dispatch another steer.
        for index in reversed(range(len(pending))):
            mid = pending[index].message_id
            if await self.store.input_ready(run.session_id, mid) or await self._transcript.release_unstored_steer(
                run.session_id, run.turn_id, mid, run.attempt_by_input[mid],
            ):
                pending = pending[:index + 1]
                break
        else:
            return None
        for item in pending[:-1]:
            mid = item.message_id
            while not await self.store.input_ready(run.session_id, mid):
                owner = await asyncio.to_thread(self._active_turn, run.session_id)
                if not owner or owner['id'] != run.turn_id or run.stop_requested or self._service_stopping(run):
                    raise RunAborted()
                receipt = await self.controller.session_turns._finish_steer(
                    mid, steer_result(SteerOutcome.ACCEPTED, turn_id=run.turn_id),
                    context=run.request.context, expected_attempt_id=run.attempt_by_input[mid],
                )
                if receipt.state == 'accepted':
                    break
                if receipt.state != 'reconciling_steer' or receipt.reason != 'receipt_persistence_lost':
                    raise RunAborted()
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(run.stop_event.wait(), 0.1)
            await self.store.consume_input(run.session_id, mid, item.message)
        run.reason = None
        run.overflow_relieved = False
        return pending[-1]

    async def _can_redeliver_pending(self, run: _Run) -> bool:
        """Only a definite pre-output failure may grant a new send for untouched Bot inputs."""
        if (
            run.stop_requested or self._service_stopping(run) or run.final_row or run.reason != "error"
            or run.cause is None or not run.cause.pending_input_retry
        ):
            return False

        def bot() -> bool:
            with self._engine.connect() as conn:
                return is_bot_session(conn, run.session_id)

        if not await asyncio.to_thread(bot):
            return False
        entries = (await self.store.load_for_run(run.session_id)).entries
        return not open_tool_calls(entries)

    async def _admit_returned_inputs(self, run: _Run, *, defer_continuation: bool = False) -> tuple[int, ...]:
        """Inputs a stopped or failed run accepted but did not consume enter the context (T3).

        They belong to the Turn that accepted them and share its outcome, as a message
        merged into another backend's stopped or failed turn does; the next Turn
        answers them with the full context. After a Stop the next Turn brings them
        itself, and its copies take the place of these rows (``carry_projection``).
        """
        consumed: list[int] = []
        if run.agent is None:
            return ()
        try:
            pending = await run.agent.take_pending_inputs()
            if pending and defer_continuation and await self._deferred_continuation_open(run.session_id):
                # Durable accepted rows restore the queue at resume, including after shutdown.
                return ()
            for i, item in enumerate(pending):
                if not await self.store.input_ready(run.session_id, item.message_id):
                    run.deferred_steers = pending[i:]
                    break
                entry = await self.store.consume_input(run.session_id, item.message_id, item.message)
                consumed.append(entry.context_seq)
        except Exception:
            # The rows stay accepted and unconsumed: the recovery owner admits them (T3)
            # without waiting for the Session's next message.
            logger.exception("Vibey could not admit returned inputs for Session %s", run.session_id)
            self._schedule_recovery()
        return tuple(consumed)

    # --- resume (recovery.md T2, T3) -------------------------------------------

    async def _resume(
        self,
        runtime: _SessionRuntime,
        *,
        stop: Optional[asyncio.Event] = None,
        defer_continued: bool = False,
        wait_for_legacy: bool = False,
        pending: tuple[AgentInput, ...] = (),
    ) -> bool:
        """T2, then T3. A deferred job lookup leaves both steps to the recovery owner."""
        session_id = runtime.session_id
        # T2 before every run: idempotent, and a Turn that waited behind an aborted one
        # finds the call that abort left open on the same, still-held runtime.
        settled = await self._settle_open_calls(
            runtime, stop=stop, defer_continued=defer_continued, wait_for_legacy=wait_for_legacy,
        )
        if settled is not True:
            # None means T2 is already owned by a continuing Turn, not missing evidence.
            return settled is None
        if not runtime.cwd:
            runtime.cwd = await asyncio.to_thread(self._session_workdir, session_id)
        if (defer_continued or stop is not None) and await self._deferred_continuation_open(session_id):
            # T3 cannot close an Anthropic server-tool turn. Startup leaves the accepted
            # rows untouched; Agent.resume restores them to its queue before admission opens.
            return True
        waiting = {item.message_id for item in pending}
        for item in await self._recovered_inputs(session_id):
            if item.message_id not in waiting:
                await self.store.consume_input(session_id, item.message_id, item.message)
        from storage.person_stop import finish_vibey

        try:
            await asyncio.to_thread(finish_vibey, self._engine, session_id, starting=runtime.run is not None)
        except Exception:
            # The Stop already settled. Its optional context must not cost the next input.
            logger.warning("Could not finish Stop context for Session=%s", session_id)
        return True

    async def _deferred_continuation_open(self, session_id: str) -> bool:
        turn = await asyncio.to_thread(self._active_turn, session_id)
        if turn is None:
            return False
        entries = [row for row in await self.store.load_turn(session_id, str(turn["id"])) if row.message is not None]
        position = in_flight_position([row.message for row in entries])
        return (
            position is not None
            and bool(pending_hosted(entries[position].message))
            and await asyncio.to_thread(self._work_state, str(turn["id"])) == "open"
        )

    def _active_turn(self, session_id: str) -> Optional[dict[str, Any]]:
        with self._engine.connect() as conn:
            return delivery_store.active_turn(conn, session_id)

    async def _resume_steers(self, turn: _Run) -> tuple[AgentInput, ...]:
        recovered = await self._recovered_inputs(turn.session_id)
        pending = turn.deferred_steers
        # A receipt may have committed since take_pending_inputs. Keep the
        # in-process queue's order, without restoring a second copy from T3.
        waiting = {item.message_id for item in pending}
        return tuple(item for item in recovered if item.message_id not in waiting) + pending

    async def _recovered_inputs(self, session_id: str) -> tuple[AgentInput, ...]:
        inputs = []
        pending = await asyncio.to_thread(self._unconsumed_inputs, session_id)
        for message_id, text_value, files, delivery, handoff in pending:
            metadata = await self._input_metadata(delivery)
            if handoff:
                metadata = replace(metadata or AgentInputMetadata(), handoff=handoff)
            message = await self._render_input(session_id, text_value, files, metadata)
            inputs.append(AgentInput(message_id, message, time.monotonic() if delivery.get('_waiting_person') else None))
        return tuple(inputs)

    async def _input_metadata(self, delivery: dict[str, Any]) -> Optional[AgentInputMetadata]:
        """A recovered input's sender facts, from the owner the live steer path uses (T3).

        ``SessionTurnManager`` rebuilds the Delivery's context, including a scheduled
        or agent-authored input's provenance, and asks the message handler, so the
        input renders after a restart exactly as it would have live.
        """
        owner = getattr(getattr(self.controller, "session_turns", None), "_steer_input_metadata", None)
        if not callable(owner):
            return None
        try:
            return await owner([delivery])
        except Exception:
            # The input is admitted regardless (T3 never drops one): a recovered input whose
            # sender facts cannot be rebuilt must not stop every later Turn of the Session.
            logger.exception("Vibey could not rebuild sender facts for input %s", delivery.get("id"))
            return None

    async def _settle_left_open(self, runtime: _SessionRuntime, *, resetting: bool = False) -> bool:
        """T2 as soon as a run ends without completing (a Stop, a failure), not at the Session's next resume.

        The calls the run was executing then carry what their jobs recorded, such as a
        Stop's reason, while the Turn's own outcome is still being settled.
        """
        try:
            if await self._settle_open_calls(runtime) is True:
                return True
        except Exception as exc:
            if resetting and isinstance(exc, TranscriptError) and exc.model_row is not None:
                raise
            # The calls stay open, and the recovery owner settles them once this Turn releases the Session.
            logger.exception("Vibey could not settle the calls a run left open in Session %s", runtime.session_id)
        self._schedule_recovery()
        return False

    async def _settle_open_calls(
        self,
        runtime: _SessionRuntime,
        *,
        stop: Optional[asyncio.Event] = None,
        defer_continued: bool = False,
        wait_for_legacy: bool = False,
    ) -> Optional[bool]:
        """T2: one committed result for every open tool call, chosen from its job's state.

        ``False`` means job lookup is still pending; ``None`` means the continuing Turn
        already owns T2. Neither case admits inputs or writes a result in this pass.

        With ``stop``, a job still running is first waited for as its live call would wait
        (its foreground window from the job's launch, or until ``stop``), so only a job still
        running then is handed to a Watch. With ``defer_continued``, a running job whose Turn
        is not yet settled is left to that Turn's owner.
        """
        session_id = runtime.session_id
        loaded_entries = None
        open_calls = None
        if defer_continued:
            tail_loader = getattr(self.store, "load_tail_open_tool_calls", None)
            if callable(tail_loader):
                try:
                    tail_calls = await tail_loader(session_id)
                except Exception:
                    tail_calls = None
                if tail_calls is not None:
                    open_calls = tail_calls
        if open_calls is None:
            loaded_entries = (await self.store.load_for_run(session_id)).entries
            open_calls = open_tool_calls(loaded_entries)
        if not open_calls:
            return True
        suite = self._tools()

        # The owning response was committed before its tools could start. Only responses
        # written with the slot contract can rule out a legacy (randomly named) job.
        owner_agent, owner_turn, filtered, uses_slot = await asyncio.to_thread(
            self._response_owner, open_calls[0][0].row_id,
        )

        def evidence() -> tuple[dict[CallInstance, str], list[CallInstance]]:
            found = {}
            missing = []
            for owner, call in open_calls:
                if call.name in {"read", "write", "edit"}:
                    continue  # File tools never launch a shell job.
                if suite.find_legacy_jobs is not None and call.name not in {"bash", "powershell"}:
                    continue  # Hosted tools use the gateway, not the local job host.
                instance = CallInstance(owner.session_id, owner.row_id, owner.context_seq, call.id)
                started = time.monotonic()
                job_id = suite.find_job(instance)
                if job_id is not None:
                    found[instance] = job_id
                elif suite.find_legacy_jobs is not None:
                    missing.append(instance)
                logger.info(
                    "Vibey job lookup session=%s response=%s call=%s path=window outcome=%s seconds=%.3f",
                    instance.session_id, instance.response_id, instance.tool_call_id,
                    "hit" if job_id is not None else "miss", time.monotonic() - started,
                )
            return found, missing

        job_ids, missing = await asyncio.to_thread(evidence)
        legacy: dict[CallInstance, asyncio.Future[Optional[str]]] = {}
        if missing:
            if not uses_slot:
                for instance in missing:
                    if instance not in self._legacy_jobs:
                        self._legacy_jobs[instance] = asyncio.get_running_loop().create_future()
                    legacy[instance] = self._legacy_jobs[instance]
                self._schedule_legacy_jobs()
                for instance, lookup in legacy.items():
                    if not lookup.done() and not wait_for_legacy:
                        return False
                    job_id = await asyncio.shield(lookup)
                    if job_id is not None:
                        job_ids[instance] = job_id
            elif self._startup_recovery_started and not self._post_readiness.is_set():
                if not wait_for_legacy:
                    return False
                await self._post_readiness.wait()

        work = await asyncio.to_thread(self._work_state, owner_turn)
        if (
            defer_continued
            and work == "open"
            and any(suite.jobs.status(job_id).state == "running" for job_id in job_ids.values())
        ):
            return None
        # We are going to commit settled tool_result rows now. If we arrived via
        # the bounded tail probe, load the full runtime transcript once so
        # settle_open_calls validates against canonical history (including any
        # earlier open call) without loading the transcript twice.
        if loaded_entries is None:
            loaded_entries = (await self.store.load_for_run(session_id)).entries
            full_open = open_tool_calls(loaded_entries)
            if full_open != open_calls:
                open_calls = full_open
                if not open_calls:
                    return True
                owner_agent, owner_turn, filtered, uses_slot = await asyncio.to_thread(
                    self._response_owner, open_calls[0][0].row_id,
                )
                job_ids, missing = await asyncio.to_thread(evidence)
                if missing:
                    if not uses_slot:
                        for instance in missing:
                            if instance not in self._legacy_jobs:
                                self._legacy_jobs[instance] = asyncio.get_running_loop().create_future()
                            legacy[instance] = self._legacy_jobs[instance]
                        self._schedule_legacy_jobs()
                        for instance, lookup in legacy.items():
                            if not lookup.done() and not wait_for_legacy:
                                return False
                            job_id = await asyncio.shield(lookup)
                            if job_id is not None:
                                job_ids[instance] = job_id
                    elif self._startup_recovery_started and not self._post_readiness.is_set():
                        if not wait_for_legacy:
                            return False
                        await self._post_readiness.wait()
                work = await asyncio.to_thread(self._work_state, owner_turn)
                if (
                    defer_continued
                    and work == "open"
                    and any(suite.jobs.status(job_id).state == "running" for job_id in job_ids.values())
                ):
                    return None
        if work == "stopped" and stop is None:
            # A Stop settled the Turn while its command outlived the run: it ends the command,
            # as it ends a live foreground command, rather than leaving it to a Watch.
            stop = asyncio.Event()
            stop.set()
        wait_running = None
        if stop is not None and suite.wait_recovered is not None:
            wait_recovered = suite.wait_recovered
            person_at = None
            if owner_turn and job_ids and not stop.is_set():
                with suppress(Exception):  # Missing timing evidence leaves the original foreground window.
                    person_at = await asyncio.to_thread(self._waiting_person_at, owner_turn)

            async def wait_running(call: Any, job_id: str) -> Any:
                return await wait_recovered(call, job_id, stop, person_at)

        async def render_recovered(call, job_id, status, watch_id):
            result = await suite.render_recovered(call, job_id, status, watch_id)
            if result is not None and filtered and call.name in LOCAL_TOOL_HOOKS:
                # The original response carries the frozen policy, even if Settings changed or the process died.
                # T2 stays side-effect-free: no hook/model/command rerun, and never release the unfiltered log.
                return interrupted_local_result(result, lambda key, **values: i18n_t(key, self._language(), **values))
            return result

        with self.store.writing_as(session_id, owner_agent, turn_id=owner_turn):
            await settle_open_calls(
                session_id=session_id,
                store=self.store,
                jobs=suite.jobs,
                job_ids=job_ids,
                render_result=render_recovered,
                wait_running=wait_running,
                entries=loaded_entries,
            )
        for instance in legacy:
            self._legacy_jobs.pop(instance, None)
        # Recovery commits results without ToolFinished events. For the live
        # owner, publish their settled projection now, before a terminal (or an
        # automatic continuation) can clear/reuse the browser's activity buffer.
        # Startup recovery with no live owner remains a durable read-only update.
        run = self._run_for(session_id, owner_turn)
        if run is not None:
            for owner, call in open_calls:
                await self.controller.message_dispatcher.publish_tool_projection(
                    run.request.context, owner.row_id, call_id=call.id,
                )
        return True

    def _work_state(self, turn_id: Optional[str]) -> str:
        """Where the Turn owning an open call stands: ``open``, ``stopped``, or ``settled``.

        A Turn a restart cut stays open and reruns in place, so its call's Turn is the one
        that continues it. ``stopped``: a Stop or a replacement canceled that Turn, or a stop
        asked of it is not yet settled (``stop_requested``; it never reruns).
        """
        from core.restart_resume import stop_requested

        if not turn_id:
            return "settled"
        with self._engine.connect() as conn:
            turn = delivery_store.get_turn(conn, turn_id)
            if turn is not None and turn["state"] in delivery_store.TURN_OWNER_STATES:
                return "stopped" if stop_requested(conn, turn) else "open"
        if turn is None:
            return "settled"
        return "stopped" if turn.get("terminal_outcome") == "canceled" else "settled"

    def _response_owner(self, row_id: str) -> tuple[Optional[str], Optional[str], bool, bool]:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(messages.c.author_name, messages.c.metadata_json).where(messages.c.id == row_id)
            ).first()
        if row is None:
            return None, None, False, False
        metadata = _json_object(row.metadata_json)
        return row.author_name, metadata.get("turn_id"), metadata.get(RECOVERY_MARKER) is True, metadata.get(_CALL_JOB_SLOT) is True

    def _job_route(self, meta: Mapping[str, Any]) -> dict[str, Any]:
        return self.job_route_for(self._engine, meta)

    @classmethod
    def job_route_for(cls, engine, meta: Mapping[str, Any]) -> dict[str, Any]:
        """A job Watch's Agent and authorization, from the job's owning Turn (fail closed).

        The same rule for every hand-over, in a Turn or at startup: the owning response
        is the one the job's call instance names; its Turn is the one whose input the
        response answers, and that Turn's initial input row carries the principal and
        its persisted resource snapshot.
        A remote Turn without a usable snapshot, or a job whose Turn cannot be found, is
        handed over as unverifiable: owned, but never followed up.
        """
        from core.caller_context import caller_context_from_platform_payload
        from storage.resource_access_service import (
            RESOURCE_USER_CONTEXT_METADATA_KEY,
            ResourceAccessError,
            resource_user_context_from_metadata,
        )

        call = call_instance(meta)
        if call is None:
            return {"unverifiable_remote": True}
        session_id = call.session_id
        with engine.connect() as conn:
            owner = conn.execute(
                select(messages.c.author_name, messages.c.metadata_json).where(
                    messages.c.id == call.response_id,
                    messages.c.session_id == session_id,
                    messages.c.context_seq == call.response_seq,
                )
            ).first()
            origin = cls._turn_initial_input(
                conn, session_id, call.response_seq, turn_id=_json_object(owner.metadata_json).get("turn_id")
            ) if owner else None
        if owner is None or origin is None:
            return {"unverifiable_remote": True}
        route: dict[str, Any] = {"agent_name": owner.author_name} if owner.author_name else {}
        metadata = _json_object(origin["metadata_json"])
        caller = caller_context_from_platform_payload(
            {"agent_session_id": session_id, "platform": origin["platform"], "message_metadata": metadata},
            message=SimpleNamespace(
                platform=origin["platform"], user_id=origin["author_id"] or "", channel_id=None,
                message_id=None, thread_id=None,
            ),
        )
        if caller is None or not caller.is_remote:
            return route
        try:
            context = (
                resource_user_context_from_metadata({RESOURCE_USER_CONTEXT_METADATA_KEY: caller.resource_user_context})
                if caller.resource_user_context
                else None
            )
        except ResourceAccessError:
            context = None
        if context is None:
            return {**route, "unverifiable_remote": True}
        return {**route, "user_context": context}

    @staticmethod
    def _turn_initial_input(
        conn: Any, session_id: str, before_seq: int, *, turn_id: Optional[str] = None
    ) -> Optional[dict]:
        """The response's durable Turn input; legacy responses use context order."""
        if turn_id is not None:
            row = conn.execute(
                select(messages.c.platform, messages.c.author_id, messages.c.metadata_json)
                .select_from(
                    session_turns.join(message_deliveries, message_deliveries.c.id == session_turns.c.initial_delivery_id)
                    .join(messages, messages.c.id == message_deliveries.c.message_id)
                )
                .where(session_turns.c.id == turn_id, session_turns.c.session_id == session_id)
            ).mappings().first()
            return dict(row) if row is not None else None
        latest = conn.execute(
            select(messages.c.id)
            .where(
                messages.c.session_id == session_id,
                messages.c.context_seq.is_not(None),
                messages.c.context_seq < before_seq,
                messages.c.type.in_(INPUT_TYPES),
            )
            .order_by(messages.c.context_seq.desc())
            .limit(1)
        ).scalar()
        if latest is None:
            return None
        # The Turn that wrote it, in any state: the hand-over may come after that Turn settled
        # (T2 at a later resume, or a retried recovery pass after T4).
        turn_id = conn.execute(
            select(message_deliveries.c.turn_id)
            .where(message_deliveries.c.message_id == latest, message_deliveries.c.turn_id.is_not(None))
            .limit(1)
        ).scalar()
        initial_id = latest
        if turn_id is not None:
            initial_id = conn.execute(
                select(message_deliveries.c.message_id)
                .select_from(
                    session_turns.join(message_deliveries, message_deliveries.c.id == session_turns.c.initial_delivery_id)
                )
                .where(session_turns.c.id == turn_id)
            ).scalar() or latest
        row = conn.execute(
            select(messages.c.platform, messages.c.author_id, messages.c.metadata_json).where(messages.c.id == initial_id)
        ).mappings().first()
        return dict(row) if row is not None else None

    def _unconsumed_inputs(
        self, session_id: str,
    ) -> list[tuple[str, str, list[FileAttachment], dict[str, Any], str | None]]:
        """Inputs accepted into a ``vibey`` Turn but never consumed, in acceptance order.

        Only Turns this backend ran count, so history from an earlier backend of the
        same Session never enters the context.
        """
        from core.workbench_media import file_attachments_from_specs, resolve_delivery_attachments

        with self._engine.connect() as conn:
            # CROSS JOIN fixes SQLite's loop order: start with indexed live
            # inputs, then seek their Deliveries/Turns. A materialized CTE alone
            # still lets the planner scan all historical accepted Deliveries.
            rows = conn.execute(
                sql_text(
                    "select messages.id, messages.content_text, messages.content_json, "
                    "case when messages.source = 'harness' and message_deliveries.turn_role = 'steer' "
                    "then messages.metadata_json end as steer_metadata, "
                    "message_deliveries.id as delivery_id, message_deliveries.turn_role, "
                    "session_turns.dispatch_text as turn_dispatch_text, session_turns.start_receipt_json "
                    "from messages cross join message_deliveries "
                    "on message_deliveries.message_id = messages.id "
                    "cross join session_turns on session_turns.id = message_deliveries.turn_id "
                    f"where {VIBEY_RECOVERY_INPUT_PREDICATE} "
                    "and messages.session_id = :session_id "
                    "and message_deliveries.state = 'accepted' and session_turns.backend = :backend "
                    "order by message_deliveries.materialized_at, message_deliveries.turn_position, messages.id"
                ),
                {"session_id": session_id, "backend": BACKEND},
            ).mappings().all()
            inputs = []
            seen: set[str] = set()
            for row in rows:
                if row["id"] in seen:
                    continue
                seen.add(row["id"])
                content = _json_object(row["content_json"])
                delivery = delivery_store.get_delivery(conn, row["delivery_id"])
                if delivery is None:
                    continue
                if row['turn_role'] == 'steer':
                    with suppress(Exception):
                        delivery['_waiting_person'] = VibeyAgent._sender(conn, delivery)[1]
                specs = resolve_delivery_attachments(conn, delivery, content.get('attachments'))
                # A Turn's initial input is sent as the Turn's dispatch text, which the Turn owner
                # derived from its Delivery batch (attachment notes, merged scheduled inputs) and
                # keeps after acceptance; the row's display text omits that.
                text_value = (
                    row["turn_dispatch_text"]
                    if row["turn_role"] == "initial" and row["turn_dispatch_text"]
                    else row["content_text"] or ""
                )
                if row["steer_metadata"]:
                    text_value = recovered_steer_text(_json_object(row["steer_metadata"]), text_value)
                handoff = None
                if row["turn_role"] == "initial":
                    handoff = delivery_store.recorded_execution(dict(row)).get("handoff")
                inputs.append((row["id"], text_value, list(file_attachments_from_specs(specs) or ()), delivery, handoff))
        return inputs

    # --- rendering ---------------------------------------------------------------

    async def _render_input(
        self,
        session_id: str,
        message: str,
        files: Optional[Sequence[FileAttachment]],
        metadata: Optional[AgentInputMetadata],
    ) -> UserMessage:
        """The input as the model sees it: identity and time prefix, attachments, images.

        Images become context images through immutable snapshots; other files are
        listed by path, as the native backends list them. The environment block is
        added when the loop consumes the input (``AdapterTranscriptStore``).
        """
        images = []
        image_lines = []
        listed = []
        outcomes = []
        for attachment in files or ():
            if not attachment.local_path:
                continue
            mime = (attachment.mimetype or "").split(";", 1)[0].strip().lower()
            size = f", {attachment.size} bytes" if attachment.size else ""
            if mime in IMAGE_MIME_TYPES:
                try:
                    images.append(
                        await self.media.snapshot_file(
                            attachment.local_path, mime, session_id=attachment.media_topic_id or session_id,
                            name=attachment.name or None
                        )
                    )
                    line = f"- Image: {attachment.local_path} ({attachment.mimetype}{size})"
                    image_lines.append(line)
                    listed.append(line)
                    if attachment.media_token:
                        outcomes.append((attachment.media_token, len(images) - 1))
                    continue
                except OSError:
                    # Unreadable now: listed by path, as the native backends pass every attachment.
                    logger.warning("Vibey lists an image it could not snapshot: %s", attachment.local_path)
            line = f"- File: {attachment.local_path} ({attachment.mimetype}{size})"
            listed.append(line)
            if attachment.media_token:
                outcomes.append((attachment.media_token, line))
        body = message or ""
        if listed:
            body = "\n".join([body, "", "[User Attachments]", *listed]) if body.strip() else "\n".join(
                ["[User Attachments]", *listed]
            )
        if metadata is not None:
            metadata = replace(metadata, in_sight=await asyncio.to_thread(self._said_in_sight, session_id))
        composed = self.compose_input(body, metadata)
        rendered = composed.text
        if metadata and metadata.original_hardware_input:
            # Carry finds the handoff at the start of this block; context
            # edits find the original words at its end, before attachments.
            silence = ("send nothing and end without a word."
                       if metadata.speaks_by_send else "use <silent>reason</silent>.")
            guidance = f"{_DEVICE_ANSWER} {_DEVICE_NO_REPLY} {silence}"
            rendered = composed.header + guidance + "\n" + composed.text[len(composed.header):]
        content = ([text_block(rendered)] if rendered or not images else []) + images
        handoff = (metadata.handoff or "").rstrip() if metadata else ""
        quotes_body = bool(metadata and metadata.quotes_body())
        unnumbered_room = bool(metadata and metadata.room and metadata.room.number is None)
        if outcomes or metadata:
            from storage.carry_members import RenderedInput

            return RenderedInput(
                tuple(content),
                header=composed.header,
                handoff_chars=len(handoff) if composed.header.startswith(handoff + "\n\n") else 0,
                line=composed.line,
                letters=metadata.letters() if metadata else (),
                said=composed.said,
                body_text_block=bool(rendered or not images),
                files=tuple(outcomes),
                image_lines=tuple(image_lines),
                quoted_body=quotes_body,
                unnumbered_room_header=unnumbered_room,
            )
        return UserMessage(content=tuple(content))

    def _said_in_sight(self, session_id: str) -> tuple[str, ...]:
        """What need not be said again above an input. Without an answer everything is said."""
        from storage import in_sight

        try:
            with self._engine.connect() as conn:
                return in_sight.said(conn, session_id)
        except Exception:
            logger.warning("Could not read what Session=%s still sees", session_id, exc_info=True)
            return ()

    def _committed_display(self, message: AssistantMessage, *, final: bool, replied: bool = False) -> str:
        # The row is queryable even before dispatch (or if delivery fails). Hide
        # declarations here too, but keep the source intact for the dispatcher's
        # own parse and the model's transcript.
        source = self._display_source(message, final=final, replied=replied)
        if "<envelope" not in source:
            return source
        return process_reply(source, include_quick_replies=False, keep_file_links=True).visible_text

    def _display_source(
        self, message: AssistantMessage, *, final: bool, replied: bool = False
    ) -> str:
        """The text a surface renders a response from: its text blocks without silent blocks.

        A final without
        text of its own (``final_outcome`` failed) is explained by localized copy:
        the refusal or safety explanation, else the empty-reply one, so the row
        never shows nothing for a failed Turn (loop-control.md section 2).
        """
        value = render_text(message)
        if _is_quiet_refusal(message):
            return ""
        # A textless normal stop needs no explanation if the Turn already replied.
        if final and not value.strip() and not replied:
            terminal_notice = _terminal_refusal_notice(message)
            if terminal_notice is not None:
                return refusal_notice_text(terminal_notice, self._language())
            kind = message.stop_reason if message.stop_reason in _EXPLAINED_STOPS else "empty_response"
            return error_text(kind, self._language())
        return _visible(message)(value)

    async def _prompt_inputs(
        self, request: AgentRequest, session_id: str, cwd: str, *, model: str, speaks_by_send: bool, preview: bool = False,
    ) -> _FolderInputs:
        """One budget for all folder reads. Publish neither late results nor stale caller identity."""
        from config.workdirs import ensure_workdir
        from core.managed_skills import discover_skills, managed_skill_project_base
        from core.mcp_hub.prompt import build_mcp_prompt_blocks

        base = managed_skill_project_base(request.context)
        key = [cwd, base or "", request.vibe_agent_id or ""]

        def read():
            if preview and not Path(cwd).is_dir():
                raise ValueError("request_preview_workdir_unavailable")
            if cwd and not preview:
                ensure_workdir(cwd, refuse_former=True)
            candidates = discover_skills(cwd, project_base=base) if cwd else None
            mcp = build_mcp_prompt_blocks(cwd or None, base)
            environment = self._turn_environment(request, cwd)
            files = load_instruction_files(cwd, paths.get_global_instructions_path(), include_empty=True)
            rg = shutil.which("rg", path=environment.get("PATH", "")) is not None
            return candidates, mcp, environment, files, rg, os.path.realpath(cwd) if cwd else ""

        def render(result, unavailable, *, saved_only=False):
            if result is not None:
                candidates, mcp, environment, files, rg, resolved = result
                sections, catalog = self._avibe_sections(
                    request, cwd, model=model, speaks_by_send=speaks_by_send, folder_blocks=mcp, resolved_cwd=resolved,
                    skill_candidates=candidates,
                )
                return _FolderInputs(sections, catalog, files, environment, rg, key)
            previous = self.prompt_snapshots.load(session_id)
            prefix = with_folder(previous.snapshot.prefix, cwd, key) if previous else None
            if saved_only and not prefix:
                return None
            saved = [RenderedPromptBlock(item.id, item.content) for item in prefix.components
                     if item.id.startswith(("skills-", "mcp-")) or item.id == "vault-routing-prompt"] if prefix else []
            sections, _ = self._avibe_sections(
                request, cwd, model=model, speaks_by_send=speaks_by_send, folder_blocks=saved,
                notice="" if prefix else f"[The folder {unavailable} does not answer. Its AGENTS.md and Skills could not be read.]",
            )
            # Defer the normal PATH check to the command's own folder read.
            # A busy or silent workspace cannot tell us whether Git is missing,
            # and it may answer again long before this Turn ends.
            return _FolderInputs(sections, None, (), self._turn_environment(request, None), False,
                                 key if prefix else None, prefix, defer_command_path=True)

        unavailable = cwd
        try:
            try:
                result = await read_folder(cwd, read, fallback_on_flush=True)
            except FolderFlushing:
                # A first Turn must not miss its Project rules just because
                # another Session is flushing a file. Only reuse a matching read.
                saved = await asyncio.to_thread(render, None, cwd, saved_only=True)
                if saved is not None:
                    return saved
                result = await read_folder(cwd, read)
        except (FolderTimeout, InterruptedError) as exc:
            result = None
            if isinstance(exc, FolderTimeout):
                unavailable = exc.args[0]
        # Bot, Agent roster, topic policy, Skill switches and previous
        # snapshots belong to Avibe, not the folder's health or deadline.
        return await asyncio.to_thread(render, result, unavailable)

    def _avibe_sections(
        self, request: AgentRequest, cwd: str, *, model: str, speaks_by_send: bool = False,
        folder_blocks: list[RenderedPromptBlock] | None = None, notice: str = "", skill_candidates=None,
        resolved_cwd: str | None = None,
    ) -> tuple[list[RenderedPromptBlock], Optional[dict]]:
        """Avibe's injected prompt sections, for the model the Turn's route resolved, and the skill catalog they offered.

        Built off the event loop as the other backends build them: skill resolution
        scans the ordinary static Skill directories.
        """
        from core.managed_skills import managed_skill_project_base
        from core.system_prompt_injection import (
            bot_for_turn,
            build_system_prompt_blocks,
            get_enabled_agents_for_prompt,
            get_enabled_projects_for_prompt,
        )

        context = request.context
        skill_catalog_sink: list[dict] = []

        def build() -> list[RenderedPromptBlock]:
            # Every lookup runs here, off the loop: the enabled-Agent list and the Bot read SQLite.
            bot = bot_for_turn(
                getattr(self.controller, "vibe_agent_store", None), agent_id=getattr(request, "vibe_agent_id", None),
                cwd=cwd, resolved_cwd=resolved_cwd, lexical_only=folder_blocks is not None and resolved_cwd is None,
            )
            topics = speaks_by_send
            slip = False
            if speaks_by_send:
                tid = (context.platform_specific or {}).get("turn_token")
                with self._engine.connect() as conn:
                    slip = turn_speech.facts(conn, tid).get("slip") is True if tid else turn_speech.slip_enabled(conn)
            return build_system_prompt_blocks(
                bot=bot,
                agent_instructions="\n".join(filter(None, (request.vibe_agent_system_prompt, notice))),
                folder_blocks=folder_blocks, skill_candidates=skill_candidates,
                backend=BACKEND,
                include_quick_replies=getattr(self.config, "reply_enhancements", True)
                and context.platform != "wechat",
                context=context,
                fallback_platform=context.platform,
                enabled_agents=get_enabled_agents_for_prompt(self.controller),
                projects=get_enabled_projects_for_prompt() if bot is not None else None,
                skills_cwd=cwd or None,
                skills_project_base=managed_skill_project_base(context),
                skill_catalog_sink=skill_catalog_sink,
                model=model,
                speaks_by_send=speaks_by_send,
                topics=topics,
                slip=slip,
            )

        sections = build()
        return sections, (skill_catalog_sink[0] if skill_catalog_sink else None)

    def _is_builtin_agent(self, request: AgentRequest) -> bool:
        """Whether the Turn runs as the backend's built-in Agent, the one the system prompt names Vibey.

        Read from the Agent record (the store's one owner of built-in identity), never from a name, so every Turn a
        Session runs as that Agent gets the same preamble and no other Agent is told it is Vibey. A Turn with no
        Agent record gets the neutral preamble.
        """
        store = getattr(self.controller, "vibe_agent_store", None)
        if store is None or not request.vibe_agent_id:
            return False
        builtin = store.get_builtin_default_agent_for_backend(BACKEND, enabled_only=False)
        return builtin is not None and builtin.id == request.vibe_agent_id

    def _turn_environment(self, request: AgentRequest, cwd: str | None) -> dict[str, str]:
        """The environment a Turn's commands run in, from the owners the other backends' shells use.

        The service's environment without its own caller provenance, then this Turn's
        caller context (``AVIBE_SESSION_ID``, ``AVIBE_CALLER_*``, so a ``vibe`` call in a
        command records where it came from), the managed-skill bindings, and verified
        Git and ripgrep on ``PATH``, composed as the Codex backend composes its shell environment.
        The Model Hub gateway token stays in the adapter.
        """
        from core.caller_context import caller_env_for_platform_payload, environment_without_caller_context
        from core.agent_path import prepend_managed_tools_to_path
        from core.managed_skills import (
            managed_skill_environment,
            managed_skill_project_base,
        )

        context = request.context
        environment = environment_without_caller_context()
        environment.update(
            caller_env_for_platform_payload(
                getattr(context, "platform_specific", None),
                message=context,
                fallback_platform=getattr(self.config, "platform", None),
            )
        )
        if cwd is None:
            # The CLI validates physical containment at discovery. Preserve
            # both lexical bindings without touching the stalled drive here.
            from core.managed_skills import SKILL_PROJECT_BASE_ENV, SKILL_WORKING_DIR_ENV
            if request.working_path:
                environment[SKILL_WORKING_DIR_ENV] = request.working_path
            environment.pop(SKILL_PROJECT_BASE_ENV, None)
            if base := managed_skill_project_base(context):
                environment[SKILL_PROJECT_BASE_ENV] = base
            return environment
        environment.update(
            managed_skill_environment(
                cwd or None,
                project_base=managed_skill_project_base(context),
            )
        )
        prepend_managed_tools_to_path(environment, base_env=environment, working_dir=cwd or None)
        return environment

    def _record_instruction_write(self, session_id: str, path: str, revision: str) -> None:
        """Only the instruction chain can affect this prefix; never accumulate unrelated file history."""
        runtime = self._runtimes.get(session_id)
        cwd = runtime.run.cwd if runtime is not None and runtime.run is not None else ""
        target = Path(path)
        directory = Path(cwd).absolute() if cwd else None
        if target == paths.get_global_instructions_path() or (
            directory is not None and target.parent in (directory, *directory.parents)
        ):
            self.prompt_snapshots.record_write(session_id, path, revision)

    def _environment_snapshot(self, session_id: str) -> tuple[str, str, bool, dict[str, EnvironmentValue]]:
        runtime = self._runtimes.get(session_id)
        run = runtime.run if runtime is not None else None
        cwd = (run.cwd if run else "") or (runtime.cwd if runtime else "")
        fields: dict[str, EnvironmentValue] = {"session": session_id}
        # The model this Session's next request uses: a rule that depends on the model (a GPT model asks first, say) can
        # only work if the Session is told. It is a field of the per-input block, not of the cached prefix; the block
        # carries it on the first input and again only when the Session is switched.
        if run is not None and run.route is not None and run.route.model:
            fields["model"] = run.route.model
        if run is not None and run.instructions_notice is not None:
            fields["instructions"] = run.instructions_notice
        return cwd, self._tools().shell, run is not None and run.slip, fields

    def _environment(self, session_id: str) -> dict[str, EnvironmentValue]:
        # Checkpoints omit all lists.
        cwd, shell, _, fields = self._environment_snapshot(session_id)
        return {**fields, **current_environment(cwd, (), shell=shell)}

    async def _input_environment(self, session_id: str) -> dict[str, EnvironmentValue]:
        cwd, shell, slip, fields = self._environment_snapshot(session_id)

        def read() -> dict[str, EnvironmentValue]:
            current = current_environment(cwd, self._watch_lines(session_id), shell=shell)
            if slip:
                current["matters"], current["waits"] = self._matters(session_id)
            return current

        return {**fields, **await asyncio.to_thread(read)}

    def _matters(self, session_id: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Names only, as for the Watches: after a checkpoint it must still know what it can change or end."""
        from storage import matters

        try:
            with self._engine.connect() as conn:
                return (tuple(f'"{row["name"]}"' for row in matters.in_hand(conn, session_id)),
                        tuple(f'"{row["name"]}" after {row["address"]}' for row in matters.waits(conn, session_id)))
        except Exception:
            logger.warning("Vibey could not list what Session=%s has in hand", session_id, exc_info=True)
            return (), ()

    def _watch_lines(self, session_id: str) -> list[str]:
        service = getattr(self.controller, "watch_service", None)
        store = getattr(service, "store", None)
        list_watches = getattr(store, "list_watches", None)
        if not callable(list_watches):
            return []
        try:
            watches = list_watches()
        except Exception:
            logger.debug("Vibey could not list Watches", exc_info=True)
            return []
        lines = []
        for watch in watches:
            if getattr(watch, "session_id", None) != session_id or not getattr(watch, "enabled", False):
                continue
            # Model context: a Watch's id, name and kind only. Its command can carry a
            # credential, and the block is persisted and sent to the provider.
            # Raw here; the block displays each line (``render_environment``).
            kind = "job" if getattr(watch, "job_target", None) else "command"
            name = str(getattr(watch, "name", None) or "").strip()
            lines.append(f'{watch.id} "{name}" {kind} running' if name else f"{watch.id} {kind} running")
        return lines

    # --- output helpers ------------------------------------------------------

    async def _emit_refusal_notice(self, run: _Run, row_id: str, notice: Any) -> None:
        if row_id in run.announced_refusals:
            return
        run.announced_refusals.add(row_id)
        copy = refusal_notice_text(notice, self._language())
        external = isinstance(getattr(notice, "who", None), str) and bool(notice.who.strip())
        skipped_id = getattr(notice, "message_id", None)
        skipped_message_id = skipped_id if isinstance(skipped_id, str) and skipped_id else None
        context = run.request.context
        payload = context.platform_specific or {}
        if "delivery_override" in payload:
            trimmed = dict(payload)
            trimmed.pop("delivery_override", None)
            context = replace(context, platform_specific=trimmed)
        from core.message_mirror import scope_id_for_context

        context_scope_id = scope_id_for_context(context) if context.platform != "avibe" else None
        context_delivery_id = str((context.platform_specific or {}).get("delivery_id") or "") or None

        def persist() -> tuple[Optional[str], Optional[dict[str, Any]]]:
            from storage.refusal_notices import record_web_notice, resolve_destination

            with self._engine.begin() as conn:
                destination = resolve_destination(
                    conn,
                    session_id=run.session_id,
                    context_platform=context.platform,
                    context_scope_id=context_scope_id,
                    context_thread_id=context.thread_id,
                    context_delivery_id=context_delivery_id,
                    skipped_message_id=skipped_message_id,
                    external=external,
                )
                if destination is None:
                    return None, None
                if destination.platform != "avibe":
                    return destination.platform, None
                row = record_web_notice(
                    conn,
                    destination=destination,
                    turn_id=run.turn_id,
                    response_id=row_id,
                    skipped_message_id=skipped_message_id,
                    text=copy,
                )
                return "avibe", row

        try:
            platform, row = await asyncio.to_thread(persist)
        except Exception:
            logger.exception("Vibey could not persist refusal notice %s", row_id)
            return
        if platform is None:
            return
        if platform == "avibe":
            if row is not None and not (context.platform_specific or {}).get("suppress_delivery"):
                from core.message_mirror import _publish_session_message

                _publish_session_message(row)
            return
        try:
            await emit_output(self.controller, context, Notice(copy))
        except Exception:
            logger.exception("Vibey could not show refusal notice %s", row_id)

    async def _emit_narration(self, run: _Run, row_id: str) -> None:
        """A non-final response through the same process path as the other backends' narration."""
        await self._emit_non_final(run, row_id, reply=False)

    async def _keep_interrupted_prefix(self, run: _Run) -> None:
        """Continue an explicitly interrupted Responses stream from its human-facing text."""
        row_id = run.half
        message = run.responses.get(row_id) if row_id else None
        if (
            run.stop_requested or row_id is None or message is None or message.error_kind != "interrupted"
            or message.origin.api != "openai_responses"
            or (run.request.context.platform_specific or {}).get("speaks_by_send")
        ):
            return
        from core.reply_enhancer import split_cut_envelope

        prefix = await self._interrupted_prefix(run, row_id)
        display = continued_display(message, prefix)
        visible = self._interrupted_text(display)
        # Filtering a cut control can trim the previous fragment's trailing
        # whitespace. The raw response still owns the control, but no new prose.
        if prefix and prefix.startswith(visible):
            run.half = None
            return
        body = visible.removeprefix(prefix)
        cut = split_cut_envelope(render_text(display))
        if cut is not None and cut[0].rstrip(" \t").endswith("\n") and not body.endswith("\n"):
            body += "\n"
        line_start = body.rfind("\n") + 1
        if not body[line_start:].strip():
            body = body[:line_start]
        if not body.strip():
            return
        # Keep the failed attempt private until the answer has a single delivery row.
        await self._transcript.append_stream_continuation(run.session_id, run.turn_id, row_id, message.origin, body)
        run.half = None
        run.kept_prefix = True

    async def _show_superseded_prefix(self, run: _Run, inputs: tuple[str, ...]) -> None:
        """A new input takes the next answer. Leave the earlier prose on its own response."""
        def read() -> tuple[str, str]:
            with self._engine.connect() as conn:
                return prefix_before_steer(conn, run.session_id, run.turn_id, inputs)

        row_id, body = await asyncio.to_thread(read)
        if not body:
            return
        output = MessageOutput(
            completes_turn=False, completes_run=False, persisted_row_id=row_id, idempotency_key=row_id,
        )
        context = run.request.context
        if routed_delivery_context(context).platform == "avibe":
            await emit_output(self.controller, context, Narration(body, unfinished=True, output=output))
        else:
            await emit_output(self.controller, context, Reply(body, output=output))

    async def _interrupted_prefix(self, run: _Run, reply_id: str | None = None) -> str:
        """The exact same prefix the transcript committed, including on restart before dispatch."""
        flags = run.request.context.platform_specific or {}
        if (not run.kept_prefix and not flags.get("vibey_resume")) or flags.get("speaks_by_send"):
            return ""

        def read() -> str:
            with self._engine.connect() as conn:
                before = None
                if reply_id is not None:
                    before = conn.scalar(select(messages.c.context_seq).where(messages.c.id == reply_id))
                    if before is None:
                        return ""
                return continuation_prefix(conn, run.session_id, run.turn_id, before=before)

        return await asyncio.to_thread(read)

    def _interrupted_text(self, message: AssistantMessage) -> str:
        body, citations = self._display_with_citations(message, final=False)
        if "<envelope" in body:
            body = process_reply(body, include_quick_replies=False, keep_file_links=True).visible_text
        return materialize_citations(body, citations) or ""

    async def _release_half(self, run: _Run, *, ended: bool = False) -> None:
        """Show the retained part of a broken answer or leave it in the process log.

        Keep it in the chat when the Turn ends on it or an explicit stream continuation uses it as its prefix.
        An attempt that replaces the answer leaves the old one in the process log, as does a stopped Turn.
        """
        row_id, run.half = run.half, None
        ended = ended and not run.stop_requested
        if row_id:
            await self._emit_non_final(run, row_id, reply=False, process_only=not ended, unfinished=ended)

    async def _emit_reply(self, run: _Run, row_id: str) -> None:
        """A completed reply later input took the final word from: a ``result`` that does not end the Turn.

        What a reply is depends on the reply alone (``docs/plans/reply-and-turn-end.md``):
        it is green, notifies, and counts as unread like the final, whatever its
        length; the steered input's answer is the Turn's next reply.
        """
        await self._emit_non_final(run, row_id, reply=True)

    async def _emit_non_final(
        self, run: _Run, row_id: str, *, reply: bool, process_only: bool = False, unfinished: bool = False
    ) -> None:
        message = run.responses.get(row_id)
        if message is None:
            return
        if not process_only and not unfinished:
            message = continued_display(message, await self._interrupted_prefix(run, row_id))
        body, citations = self._display_with_citations(message, final=False)
        if run.slip and body:
            from core.closing_slip import read

            body = read(body).prose
        elif body:
            body = await self._for_people(run.session_id, body, message, final=reply)
        if not body.strip():
            return
        event: Reply | Narration
        if reply:
            # A reply is identified by its committed row: two replies with the same
            # text stay two, and a replay of one stays one.
            event = Reply(
                body,
                citations=citations,
                output=MessageOutput(
                    completes_turn=False, completes_run=False, persisted_row_id=row_id, idempotency_key=row_id
                ),
            )
        else:
            event = Narration(
                body,
                # A partner that speaks by sending has shown nobody this text, broken off or not. Without a
                # bubble the next Turn is not told that it was read either (``append_shown_half``).
                process_only=process_only or bool((run.request.context.platform_specific or {}).get('speaks_by_send')),
                unfinished=unfinished,
                citations=citations,
                output=MessageOutput(completes_turn=False, completes_run=False, persisted_row_id=row_id),
            )
        try:
            await emit_output(self.controller, run.request.context, event)
        except Exception:
            logger.exception("Vibey could not show response %s", row_id)

    def _display_with_citations(
        self, message: AssistantMessage, *, final: bool, replied: bool = False
    ) -> tuple[str, Optional[CitationBundle]]:
        """The display text and citation bundle for provider citations or raw citation markers.

        The same text ``_display_source`` gives, with each cited span carrying a
        token that delivery writes out as a Markdown link (IM) and a badge (Web),
        through ``core.citations`` like every other backend. A marker without
        trustworthy structured source evidence is registered with an empty source
        map and becomes the localized source-unavailable fallback instead.
        """
        blocks = [(separator, block.text, block.citations or ()) for separator, block in text_parts(message)]
        if not any(citations for _, _, citations in blocks):
            body = self._display_source(message, final=final, replied=replied)
            return register_citations(
                body,
                {},
                unresolved_label=i18n_t("message.citationUnresolved", self._language()),
            )
        body, bundle = register_text_citations(
            blocks,
            unresolved_label=i18n_t("message.citationUnresolved", self._language()),
            transform=_visible(message),
        )
        if final and not body.strip():
            return self._display_source(message, final=True, replied=replied), None
        return body, bundle

    async def _source_display(self, tool: str = "web_search") -> tuple[Mapping[str, str], Optional[Mapping[str, Mapping[str, Any]]]]:
        """Each Model Hub Source's display name and current state by id, as Model Hub holds them now.

        Read through the Model Hub runtime, the one owner of its current config, off the event loop: ``self.config``
        is the controller's app config, which carries no Model Hub state, and a Source renamed, repaired, turned off
        for search or removed since must show as it is now (``core.hosted_activity.SourceState``). Without a read
        the states are None, so a card offers no repair it could not check.
        """
        runtime = getattr(self.controller, "model_hub_runtime", None)
        if runtime is None:
            return {}, None

        def read() -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
            from config.v2_config import hosted_tool_setting, model_hub_builtin_sources
            from core.handlers.model_hub.hosted_tools import search_service_settings
            from core.handlers.model_hub.fetch_readers import fetch_service_settings

            hub = runtime.snapshot()
            setting = hosted_tool_setting(hub, tool)
            display_sources = [*hub.sources, *model_hub_builtin_sources()]
            names = {source.id: source.display_name for source in display_sources if source.display_name}
            states: dict[str, dict[str, Any]] = {}
            for source in display_sources:
                state: dict[str, Any] = {"protocol": source.protocol, "vendor": source.vendor}
                if source.state.status in ("needs_action", "error"):
                    state["needs_action"] = source.state.detail_key
                service = fetch_service_settings(setting, source) if tool == "web_fetch" else search_service_settings(setting, source)
                if service is not None:
                    state["enabled"] = service["enabled"]
                states[source.id] = state
            return names, states

        try:
            return await asyncio.to_thread(read)
        except Exception:
            # Display only: the card and the line still show each Source by its id or the label it was recorded with.
            logger.warning("Vibey could not read Model Hub's Sources for display", exc_info=True)
            return {}, None

    async def _emit_hosted(self, run: _Run, activity: HostedActivity) -> None:
        """One hosted call: its line for IM and its card for the Web (``core.hosted_activity``)."""
        formatter = self._get_formatter(run.request.context)
        line = hosted_line(activity, self._language(), escape=formatter.escape_special_chars)
        try:
            await emit_output(
                self.controller,
                run.request.context,
                ToolActivity(
                    line, status_label=line, hosted=activity.to_payload(),
                    output=self._tool_output(run, activity.call_id, response_id=activity.response_id),
                ),
            )
        except Exception:
            logger.exception("Vibey could not show hosted call %s", activity.call_id)

    async def _emit_native_hosted(self, run: _Run, row_id: str) -> None:
        message = run.responses.get(row_id)
        if message is None:
            return
        names, _states = await self._source_display()
        activities = native_activities(message, source_names=names.get, response_id=row_id)
        source_ids = {activity.source_id for activity in activities if activity.source_id}
        if source_ids:
            await self.controller.message_dispatcher.publish_tool_projection(run.request.context, row_id, facts={
                "source_names": {key: names[key] for key in source_ids if key in names},
            }, publish=False)
        for activity in activities:
            await self._emit_hosted(run, activity)

    async def _emit_proxy_hosted(
        self,
        run: _Run,
        event: ToolFinished,
        *,
        duration: int | None = None,
        extra_facts: dict[str, Any] | None = None,
    ) -> None:
        """A proxied hosted call, once its result is committed: the record its executor returned."""
        call = run.tool_calls.get(event.tool_call_id)
        if call is None or call.name not in HOSTED_RESULT_TOOLS:
            return
        response_id = run.tool_responses.get(call.id)
        try:
            result = await asyncio.to_thread(self._committed_tool_result, event.event_id)
        except Exception:
            logger.exception("Vibey could not read hosted result %s", event.event_id)
            result = None
        if result is None or result.hosted is None:
            if response_id and extra_facts:
                await self.controller.message_dispatcher.publish_tool_projection(
                    run.request.context, response_id, call_id=call.id, facts=extra_facts, publish=False,
                )
            # A hosted-named call that ended without a record (a plain error result):
            # it still shows, as the tool line its start would have drawn.
            await self._emit_tool_line(run, call.name, dict(call.arguments), call_id=call.id)
            return
        names, states = await self._source_display(call.name)
        activity = proxy_activity(
            call, result.hosted, source_names=names.get, source_state=states.get if states is not None else None,
            duration_ms=duration,
        )
        if response_id:
            source_ids = {
                activity.source_id, activity.fallback_source_id,
                *(attempt.source_id for attempt in activity.attempts or ()),
            } - {None}
            facts: dict[str, Any] = {
                **(extra_facts or {}),
                "source_names": {key: names[key] for key in source_ids if key in names},
                "source_states": {key: states[key] for key in source_ids if key in states} if states is not None else None,
            }
            await self.controller.message_dispatcher.publish_tool_projection(
                run.request.context, response_id, call_id=call.id, facts=facts, publish=False,
            )
        await self._emit_hosted(run, activity)

    def _committed_tool_result(self, event_id: str) -> Optional[ToolResultMessage]:
        """The tool result a ``ToolFinished`` names: one row, by primary key."""
        with self._engine.connect() as conn:
            with conn.begin_nested():
                raw = conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == event_id)).scalar()
                if not raw:
                    return None
                raw = hydrate_tool_result(conn, raw)
        payload = json.loads(raw) or {}
        message = message_from_dict(payload.get("message") or {})
        if isinstance(message, ToolResultMessage) and message.hosted is not None:
            details = payload.get("details")
            if isinstance(details, Mapping) and details.get("hosted_route_switch") == "native_interrupted":
                message = replace(message, hosted=replace(message.hosted, route_switch="native_interrupted"))
        return message if isinstance(message, ToolResultMessage) else None

    async def _emit_tool_started(self, run: _Run, event: ToolStarted) -> None:
        if event.name in HOSTED_RESULT_TOOLS:
            # A proxied hosted call shows once, as its card, when its result lands.
            return
        call = run.tool_calls.get(event.tool_call_id)
        from core.tool_activity import private_topic_reply
        if call and private_topic_reply(event.name, call.arguments):
            return
        await self._emit_tool_line(run, event.name, dict(call.arguments) if call is not None else {}, call_id=event.tool_call_id)

    @staticmethod
    def _tool_output(run: _Run, call_id: str, *, response_id: str | None = None) -> MessageOutput | None:
        owner = response_id or run.tool_responses.get(call_id)
        return MessageOutput(
            completes_run=False, records_run_output=False, metadata={SOURCE_KEY: source_link(owner, call_id)},
        ) if owner else None

    async def _emit_tool_line(self, run: _Run, name: str, arguments: dict, *, call_id: str | None = None) -> None:
        formatter = self._get_formatter(run.request.context)
        relative = _relative_to(run.cwd)
        try:
            await emit_output(
                self.controller,
                run.request.context,
                ToolActivity(
                    formatter.format_toolcall(name, arguments, get_relative_path=relative),
                    status_label=formatter.format_toolcall_label(name, arguments, get_relative_path=relative),
                    output=self._tool_output(run, call_id) if call_id else None,
                ),
            )
        except Exception:
            logger.exception("Vibey could not show tool %s", name)

    def _response_metadata(self, session_id: str, message: AssistantMessage) -> dict[str, Any]:
        run = self._run_for(session_id, None)
        current = getattr(getattr(run, "router", None), "current", None)
        routes = getattr(getattr(current, "endpoint", None), "hosted_tools", {})
        return {
            **({PROJECTION_KEY: {"version": PROJECTION_VERSION, "backend": BACKEND, "cwd": run.cwd,
                                 "platform": run.request.context.platform, "language": self._language()}} if run else {}),
            **response_recovery_metadata(message, (
                tool for tool, route in routes.items()
                if route.mode == "proxy" and route.route_switch == "native_interrupted"
            )),
            **({RECOVERY_MARKER: True} if run and run.source_filter else {}),
            "hosted_render_epoch": HOSTED_RENDER_EPOCH,
            **({_CALL_JOB_SLOT: True} if any(
                isinstance(block, ToolCallBlock) and block.name in {"bash", "powershell"}
                for block in message.content
            ) else {}),
            **({
                "hosted_render_rule": HOSTED_RENDER_RULE,
                "hosted_render_omitted": list(message.hosted_render_omitted),
            } if message.hosted_render_rule == HOSTED_RENDER_RULE and message.hosted_render_omitted else {}),
        }

    def _on_response(
        self,
        session_id: str,
        row_id: str,
        message: AssistantMessage,
        replied: Optional[bool],
    ) -> None:
        """A response committed for the Session's run: keep what its delivery and tool events need."""
        run = self._run_for(session_id, None)
        if run is None:
            return
        run.responses[row_id] = message
        if message.stop_reason not in {"error", "aborted"}:
            run.continuations = 0
            run.continuation_started_at = None
        if replied is not None:
            run.replied[row_id] = replied
        self._note_tokens(run, message)

    def _note_tokens(self, run: _Run, message: AssistantMessage) -> None:
        usage = message.usage
        note = getattr(self.controller, "note_session_tokens", None)
        if usage is None or not callable(note):
            return
        self._note_total(run, usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens + usage.output_tokens)

    def _note_total(self, run: _Run, total: int) -> None:
        note = getattr(self.controller, "note_session_tokens", None)
        if not callable(note):
            return
        try:
            note(run.request.context, total=total)
        except Exception:
            logger.debug("Vibey token note failed", exc_info=True)

    async def _failure_copy(
        self, context: Any, kind: Optional[str], reason: Optional[str], *, overflow_relieved: bool = False
    ) -> str:
        """The failure's words. Whether the chat is a partner's is only looked up where a reset would help it."""
        partner = False
        if error_key(kind, reason=reason, overflow_relieved=overflow_relieved) in RESET_HELPS:
            def look() -> bool:
                with self._engine.connect() as conn:
                    return is_bot_session(conn, self._session_id(context))

            try:
                partner = await asyncio.to_thread(look)
            except Exception:
                logger.warning("Could not tell whether a failed chat is a partner's", exc_info=True)
        return error_text(kind, self._language(), reason=reason, partner=partner, overflow_relieved=overflow_relieved)

    async def _fail(
        self,
        request: AgentRequest,
        kind: Optional[str],
        diagnostic: str,
        *,
        reason: Optional[str] = None,
        cause: Optional[BaseException] = None,
        refusal: Optional[str] = None,
        source: bool = False,
        lost: bool = False,
        overflow_relieved: bool = False,
    ) -> None:
        """A failed Turn's notice; a Model Hub ``refusal`` copy takes precedence, as at preflight.

        Report source failures through the router. A local fault ends the Turn without charging the source.
        """
        if source:
            await self.record_model_hub_native_failure(
                request.context, diagnostic or (kind or "error"), error_kind=_hub_error_kind(kind)
            )
        output = terminal_output_for(request)
        run = self._run_for(self._session_id(request.context), (request.context.platform_specific or {}).get('turn_token'))
        if run and run.agent is not None:
            output = replace(output, metadata={**output.metadata, delivery_store.READ_THROUGH_KEY: run.agent.read_through})
        if kind:
            # The kind, never the diagnostic, so a failed Turn can be diagnosed from its notice row.
            output = replace(output, metadata={**output.metadata, "error_kind": kind})
        if lost:
            output = replace(output, metadata={**output.metadata, "connection_lost": True})
        context = request.context
        local = not source and not refusal and error_key(kind, reason=reason) == 'vibeyAgent.error.internal'
        if local:
            from core.local_failure import local_failure

            failure = local_failure(diagnostic, self._language(), kind=kind, backend=display_name_for_backend(BACKEND))
            user_copy = failure.detail
            output = replace(output, metadata={**output.metadata, 'error_kind': failure.kind,
                                                'local_error_detail': user_copy})
            gateway = getattr(getattr(self.controller, 'model_hub_runtime', None), 'turn_gateway', None)
            if gateway is not None:
                gateway.correlation.fail_hub_attempt(
                    (context.platform_specific or {}).get('turn_token'), error_kind=failure.kind,
                    local_error_detail=user_copy,
                )
        else:
            user_copy = refusal or await self._failure_copy(
                context, kind, reason, overflow_relieved=overflow_relieved
            )
        if kind == "TranscriptError":
            from modules.agents.model_hub import said_in_a_topic

            # Each start would read the same rows. Told once, the input goes back as not sent and holds up no other; of a
            # topic the Turn's owner tells it, in the main chat.
            if said_in_a_topic(context):
                mark_prewrite_recovery_required(context, "history_unreadable")
            else:
                mark_prewrite_input_retired(context, "history_unreadable", unsent=True)
        turn_id = (context.platform_specific or {}).get("turn_token")
        # Watch/Task-only failures are routed by Harness as before. An exhausted
        # empty reply to a person who steered such a Turn also owes them a notice.
        direct_empty = bool(
            not context.platform_specific.get("speaks_by_send") and kind == "empty_response" and turn_id
            and await turn_owes_direct_reply(context, self._engine, turn_id)
        )
        if direct_empty:
            output = replace(output, metadata={**output.metadata, delivery_store.DIRECT_EMPTY_REPLY_KEY: True})
        await emit_backend_failure(
            self.controller,
            context,
            BACKEND,
            # Harness can interpolate terminal_error into its own failure notice, which the user reads.
            # Keep the diagnostic of an explained stop and of a resume in the log, not in a Run's text.
            sender_text(kind, user_copy, self._language()) if kind in {*_EXPLAINED_STOPS, "UnsupportedResume"}
            else (diagnostic or (kind or "error")),
            display_text=user_copy if local else f"❌ {user_copy}",
            request=request,
            output=output,
            cause=cause,
            notify_conversation=direct_empty and bool(harness_failure_origin_run_id(context)),  # Task/Watch owns its notice.
        )

    async def _fail_preflight(self, request: AgentRequest, error: BaseException) -> None:
        from modules.agents.model_hub import hold_refused_input, hub_supply_refusal, launch_refusal_copy

        logger.warning("Vibey could not resolve its model route: %s", error)
        language = self._language()
        # Every route runs through the Model Hub: when it leaves Vibey no model (disabled, its gateway
        # off, no source), that explains the failure, and the supply refusal is the failure's cause.
        supply = await asyncio.to_thread(
            hub_supply_refusal,
            self.controller,
            BACKEND,
            language,
            agent_id=getattr(request, "vibe_agent_id", None),
            agent_name=getattr(request, "vibe_agent_name", None),
        )
        if supply is not None:
            hold_refused_input(request.context, fixed_in_models=supply.fixed_in_models)
        refusal = str(supply) if supply is not None else (
            launch_refusal_copy(self.controller, error) or error_text(None, language)
        )
        # Recorded on every start failure, as the other backends do: a no-op unless a launch is bound.
        await self.record_model_hub_native_failure(request.context, str(error))
        display = f"❌ {refusal}"
        await emit_backend_failure(
            self.controller,
            request.context,
            BACKEND,
            str(error),
            display_text=display,
            request=request,
            cause=supply or error,
        )

    # --- lookups ---------------------------------------------------------------

    def _tools(self) -> ToolSuite:
        if self._tool_suite is None:
            # Jobs live in Watch's agent_jobs_dir(), where vibe stop and the job-Watch sweep look;
            # a job's Watch takes its Agent and authorization from the job's owning Turn.
            self._tool_suite = local_tool_suite(route=self._job_route)
        return self._tool_suite

    @asynccontextmanager
    async def _held(
        self, session_id: str, *, wait: bool = True, run: Optional[_Run] = None
    ) -> AsyncIterator[Optional[_SessionRuntime]]:
        """Hold the Session's writer lock; the last holder retires its in-memory state.

        With ``wait=False`` a Session someone already holds yields ``None`` instead of
        waiting: startup recovery never blocks behind a run, which does the same work
        at its own resume. A Turn's ``run`` is published before the lock is awaited,
        so a Stop is honored even while the Turn waits for it.
        """
        runtime = self._runtimes.get(session_id)
        if runtime is None:
            runtime = self._runtimes[session_id] = _SessionRuntime(session_id)
        if not wait and runtime.lock.locked():
            yield None
            return
        runtime.holders += 1
        if run is not None:
            runtime.run = run
        try:
            async with runtime.lock:
                yield runtime
        finally:
            if run is not None:
                if runtime.run is run:
                    runtime.run = None
                run.release_references()
            runtime.holders -= 1
            if runtime.holders == 0 and runtime.run is None and self._runtimes.get(session_id) is runtime:
                del self._runtimes[session_id]
                self.store.forget(session_id)

    def _run_for(self, session_id: Optional[str], turn_id: Optional[str]) -> Optional[_Run]:
        runtime = self._runtimes.get(session_id or "")
        run = runtime.run if runtime is not None else None
        if run is None or (turn_id is not None and run.turn_id != turn_id):
            return None
        return run

    @staticmethod
    def _session_id(context: Any) -> Optional[str]:
        return BaseAgent._reserved_agent_session_id(context) or BaseAgent._session_id_from_context(context)

    def _language(self) -> str:
        return str(getattr(self.config, "language", "en") or "en")

    @staticmethod
    def _sender(conn, delivery) -> tuple[bool, bool]:
        payload = delivery_store.execution_delivery_payload(conn, delivery)
        provenance = delivery_store.scheduled_delivery_provenance(payload)
        if provenance and provenance['platform_specific'].get('im_origin'):
            return not topic_of(delivery), True
        with suppress(Exception):  # Missing optional origin evidence must not reject an input.
            return False, delivery_store.sent_by_person(conn, delivery, payload=payload)
        return False, False

    def _waiting_person_at(self, turn_id: str) -> float | None:
        with self._engine.connect() as conn:
            for row in delivery_store.deliveries_for_turn(conn, turn_id):
                if row['turn_role'] != 'steer' or row['state'] != 'accepted' or not row.get('materialized_at'):
                    continue
                seq = conn.scalar(select(messages.c.context_seq).where(messages.c.id == row['message_id']))
                if seq is None and self._sender(conn, row)[1]:
                    return datetime.fromisoformat(row['materialized_at'].replace('Z', '+00:00')).timestamp()
        return None

    def _attempt_leader(self, attempt_id: str, turn_id: str | None = None) -> tuple[Optional[str], bool, bool]:
        """Steer id, whether it comes from a room of a chat app, and whether a person sent it."""
        with self._engine.connect() as conn:
            rows = delivery_store.attempt_deliveries(conn, attempt_id) if attempt_id else []
            return (str(rows[0]['id']), *self._sender(conn, rows[0])) if rows else (None, False, False)

    def _may_join(self, attempt_id: str, turn_id: str) -> bool:
        with self._engine.connect() as conn:
            return turn_speech.may_join(conn, turn_id, [str(row["id"]) for row in delivery_store.attempt_deliveries(conn, attempt_id)])

    def _consumed(self, message_id: str) -> bool:
        with self._engine.connect() as conn:
            seq = conn.execute(select(messages.c.context_seq).where(messages.c.id == message_id)).scalar()
        return seq is not None

    def _sessions_with_open_tail(self) -> list[str]:
        """Find Sessions whose current transcript tail still owns an open call.

        The exact transcript check is intentionally downstream of durable-owner
        discovery. A nonterminal Turn, unsettled Delivery, unfinished Agent Run,
        or terminal interrupted Session tail may put a Session into the candidate
        set; the terminal tail still needs an unmatched tool call.
        """
        from sqlalchemy import func

        started = time.monotonic()
        durable_turns = self._durable_recovery_turns()
        live_done = time.monotonic()
        # The same rows own both the indexed lookup and the Session fallback
        # when a legacy response has no Turn metadata.
        candidate_sessions = durable_turns.keys() | self._durable_recovery_sessions()
        turn_ids = {turn_id for ids in durable_turns.values() for turn_id in ids}
        responses = []
        turn_started = time.monotonic()
        if turn_ids:
            # Keep this expression byte-identical to ix_messages_turn_id; SQLite
            # will otherwise fall back to the all-history transcript index.
            turn_id_expr = literal_column(f"({MESSAGE_TURN_ID_SQL})")
            with self._engine.connect() as conn:
                last_response = (
                    select(turn_id_expr.label("turn_id"), func.max(messages.c.context_seq).label("seq"))
                    .where(
                        turn_id_expr.in_(turn_ids),
                        messages.c.context_seq.is_not(None),
                        messages.c.type.in_(RESPONSE_TYPES),
                    )
                    .group_by(turn_id_expr)
                    .subquery()
                )
                responses.extend(
                    conn.execute(
                        select(messages.c.session_id, messages.c.context_seq, messages.c.content_json).join(
                            last_response,
                            and_(
                                turn_id_expr == last_response.c.turn_id,
                                messages.c.context_seq == last_response.c.seq,
                            ),
                        )
                    ).all()
                )

        # Legacy rows predating the per-response Turn metadata still need the
        # session-based check. Restrict that fallback to durable Sessions for
        # which the indexed Turn lookup found no response at all.
        legacy_started = time.monotonic()
        seen_sessions = {str(session_id) for session_id, _seq, _raw in responses}
        legacy_sessions = candidate_sessions - seen_sessions
        if legacy_sessions:
            with self._engine.connect() as conn:
                # A grouped MAX still visits every response in a long Session.
                # Drive one descending context seek per missing owner instead;
                # the newest context row may be an input, not a response.
                owners = func.json_each(json.dumps(sorted(legacy_sessions))).table_valued("value")
                history = messages.alias("history")
                latest_id = (
                    select(history.c.id)
                    .where(
                        history.c.session_id == owners.c.value,
                        history.c.context_seq.is_not(None),
                        history.c.type.in_(RESPONSE_TYPES),
                    )
                    .order_by(history.c.context_seq.desc())
                    .limit(1)
                    .correlate(owners)
                    .scalar_subquery()
                )
                responses.extend(
                    conn.execute(
                        select(messages.c.session_id, messages.c.context_seq, messages.c.content_json)
                        .select_from(owners.join(messages, messages.c.id == latest_id))
                    ).all()
                )

        results_started = time.monotonic()
        candidates = []
        for session_id, seq, raw in responses:
            message = (_json_object(raw).get("model") or {}).get("message") or {}
            calls = [
                block for block in message.get("content") or ()
                if isinstance(block, dict) and block.get("type") == "tool_call"
            ]
            if not calls:
                continue
            with self._engine.connect() as conn:
                settled = conn.execute(
                    select(func.count()).select_from(agent_events).where(
                        agent_events.c.session_id == session_id,
                        agent_events.c.event_type == "tool_result",
                        agent_events.c.context_seq > seq,
                    )
                ).scalar()
            if settled < len(calls):
                candidates.append(str(session_id))

        logger.info(
            "Vibey recovery queries live_turns_ms=%d turn_tail_ms=%d legacy_tail_ms=%d results_ms=%d",
            round((live_done - started) * 1000), round((legacy_started - turn_started) * 1000),
            round((results_started - legacy_started) * 1000), round((time.monotonic() - results_started) * 1000),
        )
        return sorted(candidates)

    def _sessions_with_unconsumed_inputs(self) -> list[str]:
        """Sessions with inputs accepted into a ``vibey`` Turn that no run consumed (T3)."""
        with self._engine.connect() as conn:
            rows = conn.execute(
                sql_text(
                    # Initial batches come from one Session's FIFO/request; steer
                    # acceptance checks Turn ownership; both use that Session's
                    # snapshot. For each Turn state jump from one owner to the
                    # next possible input, then to the first owner at or beyond
                    # it. No matching Session can lie in either skipped gap.
                    f"""with recursive states(state) as (
                        select min(state) from session_turns indexed by ix_session_turns_recovery_owner
                        where backend = :backend
                        union all
                        select (select min(state) from session_turns indexed by ix_session_turns_recovery_owner
                                where backend = :backend and state > states.state)
                        from states where state is not null
                    ), owners(state, session_id) as (
                        select state, (select min(session_id) from session_turns indexed by ix_session_turns_recovery_owner
                                       where backend = :backend and state = states.state)
                        from states where state is not null
                        union all
                        select state, (select min(session_id) from session_turns indexed by ix_session_turns_recovery_owner
                                       where backend = :backend and state = owners.state
                                       and session_id >= (
                                           select min(session_id) from messages indexed by ix_messages_vibey_recovery_input
                                           where {VIBEY_RECOVERY_INPUT_PREDICATE}
                                             and session_id > owners.session_id
                                       ))
                        from owners where session_id is not null
                    ), vibey_sessions as materialized (
                        select distinct session_id from owners where session_id is not null
                    )
                    select v.session_id from vibey_sessions v
                    where (
                        -- Both Delivery indexes carry the same rowid within this
                        -- statement. Intersect them without loading wide Delivery
                        -- and Turn rows for inputs accepted by other backends.
                        with owned as not materialized (
                            select d.rowid as delivery_row from states s
                            cross join session_turns t indexed by ix_session_turns_recovery_owner
                              on t.backend = :backend and t.state = s.state and t.session_id = v.session_id
                            left join message_deliveries d indexed by ix_message_deliveries_recovery_owner
                              on d.state = 'accepted' and d.session_id = t.session_id and d.turn_id = t.id
                        )
                        -- A long mixed Session can have thousands of inputs from
                        -- another backend. Don't fall back to fetching all those
                        -- rows just because we reached the 129th owner. Grow the
                        -- probe from 128 keys to four per input. Stream until
                        -- the first overflow, counting Turns without Deliveries.
                        -- The budget chooses a plan, never a recovery limit.
                        select case when not exists (
                            select 1 from messages indexed by ix_messages_vibey_recovery_input
                            where {VIBEY_RECOVERY_INPUT_PREDICATE} and session_id = v.session_id
                            limit 1 offset 3
                        ) or exists (
                            select 1 from (
                                select row_number() over () as n, budget from (
                                    select max(128, 4 * count(*)) as budget
                                    from messages indexed by ix_messages_vibey_recovery_input
                                    where {VIBEY_RECOVERY_INPUT_PREDICATE} and session_id = v.session_id
                                ) cross join owned
                            ) where n > budget
                        ) then exists (
                            select 1 from messages indexed by ix_messages_vibey_recovery_input
                            cross join message_deliveries on message_deliveries.message_id = messages.id
                            cross join states s
                            cross join session_turns indexed by ix_session_turns_recovery_owner
                              on session_turns.backend = :backend and session_turns.state = s.state
                              and session_turns.session_id = message_deliveries.session_id
                              and session_turns.id = message_deliveries.turn_id
                            where {VIBEY_RECOVERY_INPUT_PREDICATE} and messages.session_id = v.session_id
                              and message_deliveries.state = 'accepted'
                        ) else exists (
                            select delivery_row from owned
                            intersect
                            select d.rowid from messages indexed by ix_messages_vibey_recovery_input
                            cross join message_deliveries d indexed by ix_message_deliveries_message
                              on d.message_id = messages.id
                            where {VIBEY_RECOVERY_INPUT_PREDICATE} and messages.session_id = v.session_id
                        ) end
                    )"""
                ),
                {"backend": BACKEND},
            ).scalars()
            return sorted({str(session_id) for session_id in rows if session_id is not None})

    def _session_workdir(self, session_id: str) -> str:
        with self._engine.connect() as conn:
            workdir = conn.execute(
                select(agent_sessions.c.workdir).where(agent_sessions.c.id == session_id)
            ).scalar_one_or_none()
        return str(workdir or "")


def _json_object(raw: Any) -> dict[str, Any]:
    import json

    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}
