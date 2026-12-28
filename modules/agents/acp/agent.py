"""Configured ACP process adapter. The controller owns registration, admission and queuing."""

from __future__ import annotations

import asyncio
import time
import weakref
from functools import partial
from dataclasses import dataclass, field
from typing import Any

from core.agent_output import Narration, TurnEnd, TurnOutcome, emit_output
from core.agent_path import prepend_managed_tools_to_path
from core.folder_health import read_folder
from core.backend_failure import emit_backend_failure
from core.caller_context import (
    AVIBE_CALLER_BACKEND_ENV,
    AVIBE_NATIVE_SESSION_ID_ENV,
    environment_without_caller_context,
)
from core.managed_skills import managed_skill_environment, managed_skill_project_base
from core.message_output import process_ended, terminal_output_for
from core.native_dispatch_phase import (
    mark_backend_dispatch_attempted,
    mark_prewrite_recovery_required,
    prewrite_user_stop_requested,
)
from core.processing_indicator import STOPPED_REACTION_EMOJI
from core.reply_enhancer import strip_cut_controls
from core.runtime_activation import RuntimeActivationIdentity
from core.system_prompt_injection import (
    build_system_prompt_injection,
    get_enabled_agents_for_prompt,
    native_prompt_folder,
    topics_have_names,
)
from modules.agents.base import AgentRequest
from vibe.i18n import t

from .client import ACP_AUTH_REQUIRED, DEFAULT_PROTOCOL_VERSION, AcpClient, AcpRpcError, AcpTransportError
from .events import AcpConfigOptionUpdate, parse_session_update
from .models import SelectionError, apply_selection, resolve_requested_model_and_effort, verify_selection
from .permissions import managed_permission_response
from .runtime_base import AcpRuntimeBase


# Leave time for an identity-checked descendant reap after EOF / TERM / KILL.
CLOSE_EOF_SECONDS = 1.0
CLOSE_TERM_SECONDS = 1.0
SHUTDOWN_SECONDS = 14.0


@dataclass
class _Turn:
    request: AgentRequest
    runtime_key: str
    reply_chunks: list[str] = field(default_factory=list)
    thought_chunks: list[str] = field(default_factory=list)
    tool_calls: dict = field(default_factory=dict)
    settled: bool = False
    written: bool = False
    responded: bool = False
    interrupted: TurnOutcome | None = None
    finished: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(eq=False)
class _Session:
    client: AcpClient
    runtime_key: str
    base_session_id: str
    session_key: str
    agent_session_id: str
    workdir: str
    epoch: int
    caller: dict[str, str]
    native_session_id: str = ""
    payload: dict = field(default_factory=dict)
    fresh: bool = False
    summary_needed: bool = False
    activation: RuntimeActivationIdentity | None = None
    active_turn: _Turn | None = None
    last_activity: float = field(default_factory=time.monotonic)
    turn_started_at: float | None = None
    spawn: asyncio.Task | None = None
    close_task: asyncio.Task | None = None
    retired: bool = False
    exit_failure: tuple[str, str] | None = None


class ConfiguredAcpAgent(AcpRuntimeBase):
    attachment_namespace = "acp"

    def __init__(self, controller: Any, *, backend_id: str, argv: tuple[str, ...]):
        super().__init__(controller)
        self.name = backend_id
        self._argv = argv
        self._epoch = 0
        self._disabled = False
        self._sessions: dict[str, _Session] = {}
        # Routing stops before a close finishes. Keep ownership from spawn through reap.
        self._owned: set[_Session] = set()
        self._shutdown: asyncio.Task | None = None
        self._session_locks = weakref.WeakValueDictionary()

    def _launch_env(self, request, caller):
        env = environment_without_caller_context()
        prepend_managed_tools_to_path(env, base_env=env, working_dir=request.working_path)
        env.update(
            managed_skill_environment(request.working_path, project_base=managed_skill_project_base(request.context))
        )
        env.update(caller)
        return env

    async def _session(self, request: AgentRequest, key: str, public: str) -> _Session:
        # Never export a native ID from the old process: a peer with no continuation
        # creates a new one *after* spawn. The public ID remains stable in both cases.
        caller = self._caller_env(request)
        caller.pop(AVIBE_NATIVE_SESSION_ID_ENV, None)
        caller[AVIBE_CALLER_BACKEND_ENV] = self.name
        s = self._sessions.get(key)
        previous = None
        if s:
            if s.active_turn is not None:
                raise RuntimeError("acp_turn_already_active")
            desired_native = self._reserved_native_session_id(request.context, backend=self.name)
            same_session = (
                s.agent_session_id == public
                and s.workdir == request.working_path
                and (not desired_native or s.native_session_id == desired_native)
            )
            if same_session and s.epoch == self._epoch and s.caller == caller and s.client.is_alive:
                return s
            previous = s.native_session_id if same_session and not s.fresh else None
            await self._close_session(s)
        native = await asyncio.to_thread(
            self._resolve_stored_native_session_id, request, previous_native_session_id=previous
        )
        from .child_owner import for_controller

        from config.workdirs import ensure_workdir

        if request.working_path:
            await read_folder(request.working_path, lambda: ensure_workdir(request.working_path, refuse_former=True))
        env = await read_folder(request.working_path, lambda: self._launch_env(request, caller))
        client = AcpClient(self._argv, cwd=request.working_path, env=env,
                           prepare_launch=partial(for_controller(self.controller).prepare, self.name))
        s = _Session(
            client, key, request.base_session_id, request.session_key, public, request.working_path, self._epoch, caller
        )
        if self._disabled:
            raise RuntimeError("runtime_retired")
        self._owned.add(s)
        s.spawn = asyncio.create_task(client.start())
        try:
            await asyncio.shield(s.spawn)
            if s.retired:
                raise RuntimeError("runtime_retired")
            handshake = await client.initialize()
            version = handshake.get("protocolVersion")
            if type(version) is not int or version != DEFAULT_PROTOCOL_VERSION:
                raise AcpTransportError("unsupported_protocol")
            if native and (client.supports_resume or client.supports_load):
                # send_request drains its notification barrier before returning. No
                # live output or permission callback is installed during history replay.
                resume = client.session_resume if client.supports_resume else client.session_load
                s.payload = await resume(native, request.working_path)
                if s.payload.get("sessionId", native) != native:
                    raise AcpTransportError("native_session_mismatch")
                s.native_session_id = native
            else:
                s.payload = await client.session_new(request.working_path)
                sid = s.payload.get("sessionId")
                if not isinstance(sid, str) or not sid.strip():
                    raise AcpTransportError("session_failed")
                s.native_session_id = sid
                s.fresh = True
                s.summary_needed = bool(native)
            client.on_notification(lambda m, p: self._notify(s, m, p))

            async def permission(method, params):
                turn = s.active_turn
                return managed_permission_response(
                    method,
                    params,
                    session_id=s.native_session_id,
                    active=bool(
                        not s.retired and turn and turn.written and not turn.responded and not turn.interrupted
                    ),
                )

            client.on_server_request(permission)
            if self._disabled:
                raise RuntimeError("runtime_retired")
            s.activation = self._attach_activation(key)
            self._sessions[key] = s
            return s
        except BaseException:
            await self._close_session(s)
            raise

    async def _notify(self, s, method, params):
        if method != "session/update" or s.retired or params.get("sessionId") != s.native_session_id:
            return
        update = parse_session_update(params)
        if isinstance(update, AcpConfigOptionUpdate):
            s.payload["configOptions"] = list(update.config_options)
            return
        turn = s.active_turn
        if turn and turn.written and not turn.settled and not turn.interrupted:
            await self._emit_turn_update(s, turn, update)

    def _blocks(self, request, session, model, folder):
        blocks = self._build_prompt_blocks_sync(
            request, request.input_metadata, supports_images=session.client.supports_images
        )
        if not session.fresh:
            return blocks
        platform = (
            request.context.platform
            or (request.context.platform_specific or {}).get("platform")
            or getattr(self.controller, "primary_platform", None)
        )
        instructions = build_system_prompt_injection(
            agent_instructions=request.vibe_agent_system_prompt or "",
            backend=self.name,
            include_quick_replies=getattr(self.config, "reply_enhancements", True) and platform != "wechat",
            context=request.context,
            fallback_platform=getattr(self.controller, "primary_platform", None),
            enabled_agents=get_enabled_agents_for_prompt(self.controller),
            names_topics=topics_have_names(),
            **folder,
            model=model or "",
        )
        prefix = [{"type": "text", "text": instructions}]
        if session.summary_needed and not (request.input_metadata and request.input_metadata.handoff):
            from core.session_handoff import recent_session_transcript

            summary = recent_session_transcript(
                session.agent_session_id, before_id=(request.context.platform_specific or {}).get("delivery_id")
            )
            if summary:
                prefix.append({"type": "text", "text": summary})
        return prefix + blocks

    async def handle_message(self, request: AgentRequest) -> None:
        key = self.runtime_turn_key(request)
        turn = _Turn(request, key)
        s = None
        failure = None
        reason = None
        try:
            async with self._session_lock(key):
                if self._disabled:
                    raise RuntimeError("runtime_retired")
                public = self.ensure_agent_session_id(request)
                if not public:
                    raise RuntimeError("session_identity_missing")
                s = await self._session(request, key, public)
                s.active_turn = turn
                model, effort = resolve_requested_model_and_effort(request)
                await apply_selection(s.client, s.native_session_id, s.payload, model=model, effort=effort)
                folder = await native_prompt_folder(
                    request.working_path, managed_skill_project_base(request.context),
                ) if s.fresh else {}
                blocks = await asyncio.to_thread(self._blocks, request, s, model, folder)

            def write():
                if prewrite_user_stop_requested(request.context):
                    turn.interrupted = TurnOutcome.STOPPED
                if self._disabled or s.retired or turn.interrupted:
                    raise RuntimeError("prompt_retired")
                verify_selection(s.payload, model=model, effort=effort)
                self.bind_agent_session_id(request, s.native_session_id)
                mark_backend_dispatch_attempted(request.context)
                turn.written = True
                s.fresh = s.summary_needed = False
                self.record_run_route(request.context, model, effort)
                self.mark_runtime_turn_started(request.context, activation_identity=s.activation)

            response = await s.client.session_prompt(
                s.native_session_id, blocks, before_write=write, on_response=lambda: setattr(turn, "responded", True)
            )
            reason = response.get("stopReason")
            if reason not in ("end_turn", "cancelled"):
                raise AcpTransportError("incomplete_response")
        except asyncio.CancelledError:
            if s is not None and turn.written:
                async with self._session_lock(key):
                    if not s.retired:
                        await self._close_session(s)
            raise
        except Exception as exc:
            from .child_owner import AssistantRecoveryPending

            failure = exc
            if not turn.written:
                prewrite_reason = (
                    AssistantRecoveryPending.code if isinstance(exc, AssistantRecoveryPending)
                    else str(exc) if isinstance(exc, SelectionError) else "session_failed"
                )
                mark_prewrite_recovery_required(request.context, prewrite_reason)
        finally:
            try:
                turn.settled = True
                if turn.interrupted or reason == "cancelled":
                    outcome = turn.interrupted or TurnOutcome.STOPPED
                    await emit_output(
                        self.controller,
                        request.context,
                        TurnEnd(outcome=outcome, silent=True, output=terminal_output_for(request)),
                    )
                    await self._remove_ack_reaction(
                        request, terminal_emoji=STOPPED_REACTION_EMOJI if outcome == TurnOutcome.STOPPED else None
                    )
                elif failure:
                    if half := strip_cut_controls("".join(turn.reply_chunks)).strip():
                        await emit_output(self.controller, request.context, Narration(text=half, unfinished=True))
                    # Peer-supplied RPC messages and transport exceptions can contain argv or credentials.
                    detail = (
                        "needs_sign_in"
                        if isinstance(failure, AcpRpcError) and failure.code == ACP_AUTH_REQUIRED
                        else "connection_failed"
                        if isinstance(failure, (AcpRpcError, OSError))
                        else str(failure)
                        if isinstance(failure, SelectionError)
                        else "incomplete_response"
                        if reason
                        else "session_failed"
                    )
                    language = getattr(self.config, "language", "en")
                    display = t("vibeyAgent.error.generic", language, backend=self.name)
                    if isinstance(failure, AssistantRecoveryPending):
                        detail = AssistantRecoveryPending.code
                        display = t("errors.assistantRecoveryPending", language)
                    elif isinstance(failure, SelectionError) and str(failure) == "model_selection_missing":
                        display = t("errors.agentModelRequired", language, backend=self.name)
                    output = terminal_output_for(request)
                    if s and not s.client.is_alive:
                        s.exit_failure = (detail, display)
                        output = process_ended(output) if s.client.exited else output
                    await emit_backend_failure(
                        self.controller, request.context, self.name, detail, display_text=display, request=request,
                        output=output, cause=failure,
                    )
                    await self._remove_ack_reaction(request)
                elif reason == "end_turn":
                    await self.emit_result_message(
                        request.context, "".join(turn.reply_chunks), started_at=request.started_at, request=request
                    )
            finally:
                if s and s.active_turn is turn:
                    s.active_turn = None
                    s.last_activity = time.monotonic()
                turn.finished.set()

    async def _close_session(self, session, *, intentional=True, retire_activation=True):
        session.retired = True
        if self._sessions.get(session.runtime_key) is session:
            del self._sessions[session.runtime_key]
        if retire_activation:
            self._retire_activation(session)
        was_alive = session.client.is_alive

        async def close_owned():
            # Shutdown can arrive before spawn publishes its process handle. Do not
            # cancel spawn, and never run two reapers for the same process identity.
            if session.spawn is not None:
                await asyncio.gather(session.spawn, return_exceptions=True)
            await session.client.close(
                graceful_timeout=CLOSE_EOF_SECONDS, terminate_timeout=CLOSE_TERM_SECONDS, require_reap=True
            )
            self._owned.discard(session)

        if session.close_task is None or (session.close_task.done() and session in self._owned):
            session.close_task = asyncio.create_task(close_owned())
        await asyncio.shield(session.close_task)
        return was_alive

    async def handle_stop(self, request: AgentRequest) -> bool:
        key = self.runtime_turn_key(request)
        s = self._sessions.get(key)
        turn = s.active_turn if s else None
        if not turn or turn.settled or turn.responded or not turn.written:
            return False
        turn.interrupted = TurnOutcome.STOPPED
        try:
            await asyncio.wait_for(s.client.session_cancel(s.native_session_id), 3)
            await asyncio.wait_for(turn.finished.wait(), 3)
        except (AcpTransportError, asyncio.TimeoutError):
            async with self._session_lock(key):
                if not turn.finished.is_set() and not s.retired:
                    await self._close_session(s)
        return True

    def _idle_eviction_after(self, session, idle_timeout):
        return 0 if session.epoch != self._epoch else (idle_timeout if idle_timeout > 0 else None)

    async def renew_runtime(self, argv: tuple[str, ...], *, config_save: bool = False) -> None:
        if not config_save or self._argv != argv:
            self._argv = argv
            self._epoch += 1

    async def reap_runtime_generations(self) -> None:
        await self.evict_idle_transports(0)

    async def _end(self, keys, outcome):
        interrupted = killed = False
        for key in keys:
            async with self._session_lock(key):
                s = self._sessions.get(key)
                if not s:
                    continue
                turn = s.active_turn
                if turn and not turn.settled and not turn.responded:
                    turn.interrupted = outcome
                    interrupted = True
                killed |= await self._close_session(s)
            if turn:
                await turn.finished.wait()
        return {"interrupted": interrupted, "process_killed": killed}

    async def end_session(self, base_session_id: str) -> dict[str, bool]:
        return await self._end(
            [s.runtime_key for s in self._sessions.values() if s.base_session_id == base_session_id],
            TurnOutcome.STOPPED,
        )

    async def clear_sessions(self, session_key: str) -> int:
        keys = self.runtime_turn_keys_for_session_key(session_key)
        stored = self.sessions.list_agent_sessions(session_key, self.name)
        await self._end(keys, TurnOutcome.STOPPED)
        self.sessions.clear_agent_sessions(session_key, self.name)
        return max(len(keys), len(stored or {}))

    async def shutdown_runtime(self, settle_reason: str | None = None) -> None:
        self._disabled = True
        async def drain():
            sessions = tuple(self._owned)
            turns = [s.active_turn for s in sessions if s.active_turn is not None]
            for turn in turns:
                if not turn.responded and not turn.settled:
                    turn.interrupted = TurnOutcome.TEARDOWN
            # Neither a slow handshake, an already detached close, nor a slow
            # terminal notification may prevent other children receiving EOF.
            results = await asyncio.gather(*(self._close_session(s) for s in sessions), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            await asyncio.gather(*(turn.finished.wait() for turn in turns))

        if self._shutdown is None or (self._shutdown.done() and self._owned):
            self._shutdown = asyncio.create_task(drain())
        # A timeout is not a receipt. A retry joins the same pending drain.
        await asyncio.wait_for(asyncio.shield(self._shutdown), SHUTDOWN_SECONDS)
