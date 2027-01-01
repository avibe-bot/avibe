import logging
import asyncio
import inspect
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional

from core.agent_output import Notice, emit_output
from core.inbox_events import publish_runtime_activity
from core.run_settlement import SETTLED_BY_BACKEND_REFRESH
from core.session_activities import SessionActivityRegistry
from core.message_output import (
    HARNESS_PROMPT_ECHO_SPEC_KEY,
    HARNESS_PROMPT_ECHO_TIMEOUT_SECONDS,
    terminal_output_for,
    terminal_turn_output,
)
from core.native_dispatch_phase import prewrite_user_stop_requested
from core.runtime_activation import (
    RuntimeActivationIdentity,
    RuntimeActivationRegistry,
    RuntimeActivationResolution,
)

from .base import (
    AGENT_RUNTIME_TURN_KEY,
    AGENT_RUNTIME_TURN_TOKEN,
    AGENT_TURN_TOKEN,
    AgentRequest,
    BaseAgent,
    NativeHistoryLost,
)
from .catalog import display_name_for_backend
from vibe.i18n import t as i18n_t

logger = logging.getLogger(__name__)

STALE_STOP_REASONS = {"not_active", "runtime_unavailable"}


class AgentService:
    """Registry and dispatcher for agent implementations."""

    # These clocks never decide that a turn is old. They only pace a positive
    # backend-liveness probe and confirm one definitive False result across the
    # small process-exit/terminal-delivery race window.
    _liveness_probe_interval_seconds = 1.0
    _liveness_failure_grace_seconds = 0.5
    _backend_exit_terminal_error = "backend_runtime_exited_before_terminal"

    def __init__(
        self,
        controller,
        *,
        activities: SessionActivityRegistry | None = None,
        activation_registry: RuntimeActivationRegistry | None = None,
    ):
        self.controller = controller
        self.agents: Dict[str, BaseAgent] = {}
        # Teardowns that must finish even after they failed once, such as a
        # disabled backend's processes; the idle sweep retries them.
        self._pending_operations: Dict[str, tuple[Callable[[], Awaitable[None]], Optional[asyncio.Lock]]] = {}
        self._running_operations = 0
        self.default_agent = "claude"
        self._turn_gates: dict[str, _RuntimeTurnGate] = {}
        self.activities = activities or SessionActivityRegistry()
        self.activation_registry = activation_registry or getattr(
            controller,
            "runtime_activation",
            None,
        )
        set_output_settled_callback = getattr(
            self.activities,
            "set_output_settled_callback",
            None,
        )
        if callable(set_output_settled_callback):
            set_output_settled_callback(self._on_activity_output_settled)
        # Strong refs to fire-and-forget tasks (e.g. the cancellation tidy) so the
        # event loop doesn't GC them before they run (asyncio only weak-refs tasks).
        self._background_tasks: set[asyncio.Task] = set()
        self._backend_ready: dict[str, asyncio.Event] = {}

    def _backend_ready_event(self, backend: str) -> asyncio.Event:
        event = self._backend_ready.get(backend)
        if event is None:
            event = asyncio.Event()
            event.set()
            self._backend_ready[backend] = event
        return event

    def begin_backend_drain(self, backend: str) -> None:
        self._backend_ready_event(backend).clear()

    def end_backend_drain(self, backend: str) -> None:
        self._backend_ready_event(backend).set()

    def is_backend_ready(self, backend: str) -> bool:
        return self._backend_ready_event(backend).is_set()

    async def wait_backend_ready(self, backend: str) -> None:
        await self._backend_ready_event(backend).wait()

    def runtime_activation_identity_for_request(
        self,
        backend: str,
        request: Any,
    ) -> RuntimeActivationResolution:
        agent = self.agents.get(str(backend or ""))
        resolve = getattr(agent, "runtime_activation_identity_for_request", None)
        if not callable(resolve):
            return RuntimeActivationResolution(authoritative=True)
        try:
            identity = resolve(request)
        except Exception:
            logger.exception(
                "Failed to resolve runtime activation identity for backend=%s",
                backend,
            )
            return RuntimeActivationResolution(authoritative=False)
        if identity is not None and not isinstance(
            identity,
            RuntimeActivationIdentity,
        ):
            logger.error(
                "Invalid runtime activation identity for backend=%s",
                backend,
            )
            return RuntimeActivationResolution(authoritative=False)
        return RuntimeActivationResolution(
            authoritative=True,
            identity=identity,
        )

    def runtime_activation_identity_for_session_binding(
        self,
        backend: str,
        *,
        session_anchor: str,
        workdir: str | None,
    ) -> RuntimeActivationResolution:
        """Resolve one exact disposable resource from durable Session fields.

        A backend with no registered agent has no runtime resource, which is a
        definite answer, as ``runtime_activation_identity_for_request`` gives it:
        the start goes ahead, and dispatch ends the Turn with the backend's
        not-configured notice. Calling that absence inconclusive refused the start
        and left the head queued, so the lane retried it every second for as long
        as the backend stayed unregistered (a disabled backend, or an Agent
        created for one). Only a lookup that fails is inconclusive.
        """

        agent = self.agents.get(str(backend or ""))
        resolve = getattr(
            agent,
            "runtime_activation_identity_for_session_binding",
            None,
        )
        if not callable(resolve):
            return RuntimeActivationResolution(authoritative=True)
        try:
            return RuntimeActivationResolution(
                authoritative=True,
                identity=resolve(session_anchor=session_anchor, workdir=workdir),
            )
        except Exception:
            logger.exception(
                "Failed to resolve runtime activation identity for durable "
                "Session binding: backend=%s session_anchor=%s",
                backend,
                session_anchor,
            )
            return RuntimeActivationResolution(authoritative=False)
    async def prepare_backend_restart(self, backend: str) -> None:
        agent = self.agents.get(backend)
        prepare = getattr(agent, "prepare_runtime_restart", None)
        if callable(prepare):
            await prepare()

    def has_retained_runtime_work(self) -> bool:
        """Work remains owned even after its backend leaves the routing registry."""
        return bool(
            self._running_operations
            or self._pending_operations
            or any(gate.token or gate.lock.locked() for gate in self._turn_gates.values())
            or self.activities.has_backend_work(None)
        )

    async def backend_runtime_active(self, backend: str) -> bool:
        agent = self.agents.get(backend)
        ownership_probe = getattr(agent, "runtime_ownership_snapshots", None)
        if callable(ownership_probe):
            try:
                if inspect.iscoroutinefunction(ownership_probe):
                    snapshots = await ownership_probe()
                else:
                    snapshots = await asyncio.to_thread(ownership_probe)
                if inspect.isawaitable(snapshots):
                    snapshots = await snapshots
            except Exception:
                logger.exception(
                    "Backend ownership probe failed closed for %s",
                    backend,
                )
                return True
            if snapshots is None:
                return True
            if any(snapshot.blocks_reclamation for snapshot in snapshots):
                return True
        if self.activities.has_backend_work(backend):
            return True
        probe = getattr(agent, "runtime_has_active_turns", None)
        if not callable(probe):
            return False
        try:
            return bool(probe())
        except Exception:
            logger.debug("Backend active-runtime probe failed for %s", backend, exc_info=True)
            return True

    def force_end_backend_activities(self, backend: str, *, reason: str = SETTLED_BY_BACKEND_REFRESH) -> list[Any]:
        """End every Activity of a runtime the service is tearing down itself.

        ``reason`` is the settlement: a runtime refresh, or the user disabling
        the backend.
        """
        # The cause rides on each Activity it ends, so a settlement retried
        # after a transient failure or a restart still reports it.
        completed = self.activities.end_backend(
            backend,
            status="killed",
            metadata={"interrupt_reason": reason},
        )
        for activity in completed:
            self.on_activity_terminal(activity)
        return completed

    def force_end_runtime_activities(
        self, backend: str, runtime_key: str, *, reason: str = SETTLED_BY_BACKEND_REFRESH
    ) -> list[Any]:
        """End the Activities of one runtime the service replaces or stops itself."""
        # Retained until the Run owner settles them, like a whole-backend stop,
        # so a transient settlement failure leaves something to retry.
        completed = self.activities.end_runtime(
            backend,
            runtime_key,
            status="killed",
            retain_terminal_snapshots=True,
            force=True,
            metadata={"interrupt_reason": reason},
        )
        for activity in completed:
            self.on_activity_terminal(activity)
        return completed

    def activation_has_activities(
        self, backend: str, activation_identity: Optional[RuntimeActivationIdentity]
    ) -> bool:
        """Whether a process still runs an Activity it started.

        A graceful stop must decline while one does: an Activity can outlive
        its turn and its Session's move to a newer process, so no Session
        binding names it any longer.
        """
        if activation_identity is None:
            return False
        return self.activities.has_active_for_activation(backend, activation_identity)

    def force_end_activation_activities(
        self,
        backend: str,
        activation_identities: Iterable[Optional[RuntimeActivationIdentity]],
        *,
        reason: str = SETTLED_BY_BACKEND_REFRESH,
    ) -> list[Any]:
        """End every Activity started under one of ``activation_identities``.

        A process's Activities are found by the activation it started them
        under, whatever runtime key they carry: an Activity can outlive the
        turn or thread binding that named it, and after a backend is enabled
        again a new agent's Activities can share its runtime keys. An unknown
        identity (None) proves nothing and ends nothing.
        """
        completed = []
        for identity in activation_identities:
            if identity is None:
                continue
            for runtime_key in sorted(self.activities.runtime_keys_for_activation(backend, identity)):
                # Retained until the Run owner settles them, as above.
                completed.extend(
                    self.activities.end_runtime(
                        backend,
                        runtime_key,
                        status="killed",
                        retain_terminal_snapshots=True,
                        activation_identity=identity,
                        metadata={"interrupt_reason": reason},
                    )
                )
        for activity in completed:
            self.on_activity_terminal(activity)
        return completed

    def register(self, agent: BaseAgent):
        self.agents[agent.name] = agent
        logger.info(f"Registered agent backend: {agent.name}")

    async def run_until_done(
        self,
        key: str,
        operation: Callable[[], Awaitable[None]],
        *,
        retry_lock: Optional[asyncio.Lock] = None,
    ) -> bool:
        """Run an operation that must eventually finish; True once it has.

        A backend lifecycle step with no other owner left to retry it uses
        this: a disabled agent's teardown, whose agent is already gone, or the
        poll restore of a backend enabled after its transports became ready.
        A failure is logged and kept, and ``retry_pending`` runs it again on
        every idle sweep until it succeeds, so it must be safe to repeat. A
        cancelled requester never leaves it half done. A retry holds
        ``retry_lock``, the lock the first run's caller held, so it never
        interleaves with a later change.
        """
        from core.backend_restart import finish_native_operation

        self._pending_operations.pop(key, None)
        self._running_operations += 1
        publish_runtime_activity()
        try:
            await finish_native_operation(operation())
        except Exception:
            logger.warning("%s failed; the idle sweep retries it", key, exc_info=True)
            self._pending_operations[key] = (operation, retry_lock)
            return False
        finally:
            self._running_operations -= 1
            publish_runtime_activity()
        return True

    async def retry_pending_under_lock(self, key: str, lock: asyncio.Lock) -> bool:
        """Finish an earlier teardown before acknowledging a later change under its same lock."""
        pending = self._pending_operations.get(key)
        if pending is None:
            return True
        operation, retry_lock = pending
        if retry_lock is not lock or not lock.locked():
            raise RuntimeError("teardown_lock_mismatch")
        return await self.run_until_done(key, operation, retry_lock=lock)

    async def retry_pending(self) -> None:
        for key, (operation, retry_lock) in list(self._pending_operations.items()):
            if retry_lock is None:
                await self.run_until_done(key, operation)
                continue
            async with retry_lock:
                pending = self._pending_operations.get(key)
                if pending is not None and pending[0] is operation:
                    await self.run_until_done(key, operation, retry_lock=retry_lock)

    def _on_activity_output_settled(self, activity: Any) -> None:
        agent = self.agents.get(str(getattr(activity, "backend", "") or ""))
        notify = getattr(agent, "on_activity_output_settled", None)
        if callable(notify):
            notify(str(getattr(activity, "runtime_key", "") or ""))

    def on_activity_terminal(self, activity: Any) -> bool:
        """Let the Run owner acknowledge one terminal Activity."""

        if (getattr(activity, "metadata", None) or {}).get("provenance_pending"):
            # The native task can finish before the Result classifies its Run.
            # No Run IDs is not proof that the terminal has no owner.
            return False
        service = getattr(self.controller, "scheduled_task_service", None)
        settle = getattr(service, "settle_activity_runs", None)
        if not callable(settle):
            return False
        try:
            settle(activity)
            # ``ack_recovered_terminal`` is a no-op for ordinary active or
            # output-queue entries.  Calling it for every classified terminal
            # also retires a completed foreground Activity that had to remain a
            # provenance snapshot until its Result arrived.
            self.activities.ack_recovered_terminal(activity)
            return True
        except Exception:
            logger.warning(
                "Failed to settle Runs for terminal Activity %s",
                getattr(activity, "id", ""),
                exc_info=True,
            )
            return False

    def end_activity_runtime(
        self,
        backend: str,
        runtime_key: str,
        *,
        activation_identity: RuntimeActivationIdentity | None = None,
    ) -> list[Any]:
        """Terminate one backend connection's Activities and notify Run owners."""

        completed = self.activities.end_runtime(
            backend,
            runtime_key,
            retain_terminal_snapshots=True,
            activation_identity=activation_identity,
        )
        for activity in completed:
            self.on_activity_terminal(activity)
        return completed

    def get(self, agent_name: Optional[str]) -> BaseAgent:
        target = agent_name or self.default_agent
        if target in self.agents:
            return self.agents[target]
        raise KeyError(target)

    async def _go_on_from_record(self, agent: BaseAgent, request: AgentRequest) -> None:
        """Start the Turn once more, in a new conversation of the same program that begins with Avibe's record.

        The Session owes the record now (``leave_lost_native``), so a Turn that a cut keeps from it here gets it at
        its next start. The chat says so once, before anything the new conversation answers.
        """
        await self.controller.message_handler._attach_backend_handoff(request.context, agent.name, request)
        spec = dict(request.context.platform_specific or {})
        for key in ("agent_session_target", "agent_run_target"):
            if isinstance(spec.get(key), dict):  # Read before the Turn: a chat that was forked would be forked anew.
                metadata = {name: value for name, value in (spec[key].get("metadata") or {}).items()
                            if not name.startswith("fork_source")}
                spec[key] = {**spec[key], "native_session_fork": None, "metadata": metadata}
        request.context.platform_specific = spec
        language = str(getattr(getattr(self.controller, "config", None), "language", "en") or "en")
        try:
            await emit_output(self.controller, request.context, Notice(
                i18n_t("info.goingOnFromRecord", language, backend=display_name_for_backend(agent.name))))
        except Exception:
            logger.warning("Could not say that the chat goes on from Avibe's record", exc_info=True)
        await agent.handle_message(request)

    async def handle_message(self, agent_name: str, request: AgentRequest):
        from storage.configured_assistants import configured_id

        agent = self.get(agent_name)
        admitted_adapter = agent if configured_id(agent.name) else None
        runtime_key = self._runtime_turn_key(agent, request)
        gate = self._get_turn_gate(runtime_key)
        # Only a message that is ACTUALLY queued behind a running turn shows the
        # queued 👌. The gate is held for the whole turn (released only on the
        # terminal result via the outbound dispatcher), so gate.lock.locked() here
        # means another turn for this runtime key is in flight and this message will
        # block on acquire() below — surface that wait with 👌, then promote it to
        # the running 👀 once the gate is acquired. A non-contended message skips 👌
        # entirely and goes straight to 👀 at promote_reaction_to_running, so it does
        # NOT flash 👌→👀. Reaction add/remove is owned by the processing indicator
        # and is a no-op on platforms / modes without a reaction indicator (e.g.
        # WeChat, typing-only, avibe Web).
        indicator = getattr(self.controller, "processing_indicator", None)
        queued_reaction_task: Optional[asyncio.Task] = None
        early_bubble: Optional[str] = None

        async def show_wait() -> None:
            nonlocal early_bubble
            if early_bubble is None and not gate.lock.locked():  # Else the chat's bubble is the running Turn's.
                try:
                    await self._begin_turn_status(request.context)
                finally:  # A Stop may come while it is being posted.
                    early_bubble = self._status_bubble_key(request.context)

        async def leave_unhanded() -> None:
            await self._finish_unhanded_indicator(indicator, request, queued_reaction_task)
            if early_bubble is not None:
                await self._retire_status_bubble(request.context, early_bubble)

        from modules.agents.model_hub import wait_for_own_sign_in, wait_for_the_engine

        try:
            # Before the gate: a Turn that holds it counts as running, so nobody could sign in again meanwhile and a
            # restart of the backend would wait for it.
            # Nothing overtakes it here only because the Turn owner admits one Turn per Session at a time. An input that
            # came by another road would (see the queue note below).
            await wait_for_own_sign_in(self.controller, agent.name, request, on_wait=show_wait)
            await wait_for_the_engine(self.controller, agent.name, request, on_wait=show_wait)
        except BaseException:
            await leave_unhanded()
            raise
        if indicator is not None and gate.lock.locked():
            # Contended: show the queued 👌. Fire it as a CONCURRENT task instead of
            # awaiting it here — awaiting a network reaction call before acquire()
            # would leave this turn OUT of the lock's FIFO waiter queue, so a later
            # same-runtime message could reach acquire() first and reorder prompts
            # within the session (Codex P1). Calling acquire() immediately reserves
            # this turn's place in the queue; the task adds 👌 concurrently while we
            # block, and we join it after acquiring (before promoting to 👀).
            queued_reaction_task = asyncio.create_task(indicator.show_queued_reaction(request))
        try:
            await gate.lock.acquire()
        except BaseException:
            # Cancellation (e.g. SIGTERM / shutdown) while still waiting in the
            # queue is raised by acquire() OUTSIDE the main try block below, so its
            # CancelledError handler never runs. The turn was never handed off, so
            # this path still owns the indicator: let the queued-reaction task
            # settle, then finish the 👌 and any eager typing so neither leaks.
            await leave_unhanded()
            raise
        # A restart may have started while this turn waited behind the previous
        # owner of the runtime key. Keep the key lock, wait for cutover, then
        # resolve the current adapter so the queued turn cannot enter the old
        # generation.
        try:
            await self.wait_backend_ready(agent_name)
            agent = self.get(agent_name)
            if admitted_adapter is not None and agent is not admitted_adapter:
                # Disable and re-enable cannot resurrect a waiter owned by the retired adapter.
                raise KeyError(agent_name)
        except BaseException:
            await leave_unhanded()
            if gate.lock.locked() and not gate.token:
                gate.lock.release()
            raise
        gate.token = uuid.uuid4().hex
        gate.backend = agent.name
        gate.agent = agent
        gate.runtime_started = False
        gate.runtime_progress_token = ""
        gate.task = asyncio.current_task()
        gate.context = request.context
        gate.request = request
        gate.cancel_tidy_task = None
        self._stamp_runtime_turn(request, runtime_key, gate.token)
        try:
            # Register the indicator handle for terminal/cancel cleanup BEFORE the
            # reaction awaits below. If the turn is cancelled (shutdown / supersede)
            # while promote is awaiting the reaction API, the scheduled terminal tidy
            # resolves the handle by turn token from this registry — tracking it first
            # ensures a queued 👌 or fallback typing/message indicator is still
            # finished instead of leaking on the message (Codex P2).
            self._track_processing_indicator_turn(request)
            # Settle the concurrently-added queued 👌 and promote it to the running
            # 👀 INSIDE this cancellation-managed try. A cancel (shutdown / supersede)
            # during these awaits must reach the CancelledError handler below so the
            # runtime turn is released; otherwise the gate token + lock would leak and
            # later prompts for this runtime key would block forever (Codex P1). Each
            # is individually guarded so a reaction failure can't break the turn.
            if queued_reaction_task is not None:
                try:
                    await queued_reaction_task
                except Exception:
                    logger.debug("Failed to settle queued reaction", exc_info=True)
            if indicator is not None:
                try:
                    await indicator.promote_reaction_to_running(request, agent_name=agent_name)
                except Exception:
                    logger.debug("Failed to promote reaction to running", exc_info=True)
            # INBOUND status chokepoint (one of exactly two — the other is the outbound
            # MessageDispatcher.emit_agent_message). Every turn, every source (chat /
            # scheduled / Show Page), every backend funnels through here, so this is the
            # single place that marks an avibe session "running". The matching idle /
            # failed is written by the outbound terminal result. Non-avibe turns carry
            # no workbench session id and are skipped.
            manager = getattr(self.controller, "session_turns", None)
            if manager is not None:
                on_running_async = getattr(manager, "on_running_async", None)
                if inspect.iscoroutinefunction(on_running_async):
                    await on_running_async(request.context)
                else:
                    manager.on_running(request.context)
            # Turn-start work runs HERE — after the gate/on_running confirm the
            # turn is actually running — not while it was queued behind another
            # turn. Claiming the shared per-turn trigger id and posting the
            # "starting" status bubble now means a queued turn never hijacks the
            # running turn's bubble key or posts a premature bubble. Both hooks
            # are optional and guarded so a missing hook or a bubble failure can
            # never break the turn.
            await self._begin_turn_status(request.context)
            # The Turn's PRE_TURN Show checkpoint runs off the loop; the prompt
            # waits for it so the snapshot precedes the agent's first edit (#2734).
            await self._wait_for_show_checkpoint(request.context)
            from core.agent_model_selection import require_agent_model
            from modules.agents.catalog import AGENT_BACKENDS, is_builtin_backend
            from modules.agents.model_hub import ModelSupplyRefusal, hold_refused_input, hub_supply_refusal

            if agent.name in AGENT_BACKENDS:
                has_subagent_model = request.subagent_model is not None
                requested_model = request.subagent_model if has_subagent_model else request.vibe_agent_model
                language = getattr(getattr(self.controller, "config", None), "language", "en")
                if not str(requested_model or "").strip():
                    # When the Model Hub is why there is no model to select, say so, not "select a model".
                    refusal = await asyncio.to_thread(
                        hub_supply_refusal,
                        self.controller,
                        agent.name,
                        language,
                        agent_id=getattr(request, "vibe_agent_id", None),
                        agent_name=getattr(request, "vibe_agent_name", None),
                    )
                    if refusal is not None:
                        hold_refused_input(request.context, fixed_in_models=refusal.fixed_in_models)
                        raise refusal
                try:
                    selected_model = require_agent_model(requested_model, agent.name, language)
                except ValueError as exc:
                    if not is_builtin_backend(agent.name):
                        raise
                    # A built-in backend's models all come from its Model Hub list, so Models is the fix.
                    hold_refused_input(request.context)
                    raise ModelSupplyRefusal(str(exc), fixed_in_models=True) from None
                if has_subagent_model:
                    request.subagent_model = selected_model
                else:
                    request.vibe_agent_model = selected_model
            if admitted_adapter is not None:
                await self.controller.backend_restart_coordinator.admit_configured(agent)
            if (request.context.platform_specific or {}).get("native_restart"):
                await self._resume_native(agent, request, gate)
            else:
                try:
                    await agent.handle_message(request)
                except NativeHistoryLost:
                    await self._go_on_from_record(agent, request)
            await self._flush_pending_session_bind(request.context)
            if inspect.iscoroutinefunction(remember := getattr(agent, "remember_native_store", None)):
                kept = asyncio.create_task(remember(request))  # Nobody waits for it.
                self._background_tasks.add(kept)
                kept.add_done_callback(self._background_tasks.discard)
        except asyncio.CancelledError:
            # Shutdown / SIGTERM / supersede cancels the turn mid-flight. Without a
            # terminal emit the concise status bubble stays stuck on its last
            # action. Best effort: SCHEDULE (don't await) a silent terminal result
            # so the outbound chokepoint collapses the bubble + settles the dot;
            # awaiting here would swallow the cancellation. (C3)
            #
            # The runtime turn must be released AFTER that emit runs, NOT before:
            # releasing clears the turn token, and the result branch drops any
            # emit whose turn is no longer current — so an early release would
            # make the scheduled tidy a no-op and leave the bubble stuck. Release
            # inside the scheduled task's finally; fall back to a synchronous
            # release if the emit can't be scheduled so the gate never leaks.
            # A durable pre-write Stop already owns the terminal receipt and has
            # proven that no native write happened. Release this adapter gate
            # synchronously: deferring it behind the generic terminal tidy can
            # leave the next turn waiting forever if that best-effort emit stalls.
            if prewrite_user_stop_requested(request.context):
                dispatcher = getattr(self.controller, "message_dispatcher", None)
                status_key_for_context = getattr(dispatcher, "status_key_for_context", None)
                consolidated_key = (
                    status_key_for_context(request.context)
                    if callable(status_key_for_context)
                    else None
                )
                self.release_runtime_turn_key(runtime_key, gate.token)
                defer_close_after = getattr(
                    dispatcher,
                    "defer_close_after_until_run_terminal",
                    None,
                )
                if (
                    (request.context.platform_specific or {}).get("close_after")
                    and callable(defer_close_after)
                ):
                    try:
                        defer_close_after(request.context)
                    except Exception:
                        logger.warning(
                            "Failed to defer close-after after prewrite Stop",
                            exc_info=True,
                        )
                cleanup = getattr(
                    dispatcher,
                    "finish_prewrite_stop_surfaces",
                    None,
                )
                if callable(cleanup) and consolidated_key is not None:
                    try:
                        async def _cleanup_prewrite_stop_surfaces() -> None:
                            try:
                                await cleanup(
                                    request.context,
                                    consolidated_key=consolidated_key,
                                )
                            except Exception:
                                logger.debug(
                                    "Failed to clean prewrite Stop surfaces",
                                    exc_info=True,
                                )

                        cleanup_task = asyncio.create_task(_cleanup_prewrite_stop_surfaces())
                        self._background_tasks.add(cleanup_task)
                        cleanup_task.add_done_callback(self._background_tasks.discard)
                    except Exception:
                        logger.debug(
                            "Failed to schedule prewrite Stop surface cleanup",
                            exc_info=True,
                        )
                raise

            emit = getattr(self.controller, "emit_agent_message", None)
            scheduled = False
            if callable(emit):
                try:

                    async def _tidy_on_cancel() -> None:
                        try:
                            await emit(
                                request.context,
                                "result",
                                "",
                                is_error=True,
                                level="silent",
                                output=terminal_output_for(request),
                            )
                        except Exception:
                            logger.debug("Failed to emit terminal tidy on cancellation", exc_info=True)
                        finally:
                            try:
                                await self._flush_pending_session_bind(request.context)
                            except Exception:
                                logger.debug("Failed to flush session bind on cancellation", exc_info=True)
                            finally:
                                self.release_runtime_turn(request.context)

                    tidy_task = asyncio.create_task(_tidy_on_cancel())
                    gate.cancel_tidy_task = tidy_task
                    self._background_tasks.add(tidy_task)
                    tidy_task.add_done_callback(self._background_tasks.discard)
                    scheduled = True
                except Exception:
                    logger.debug("Failed to schedule terminal tidy on cancellation", exc_info=True)
            if not scheduled:
                self.release_runtime_turn(request.context)
            raise
        except Exception as error:
            # The caller owns the user-facing failure copy. Invoke that shared
            # reporter while this runtime Turn is still current, so its notify
            # receipt is part of the terminal failure contract before the gate is
            # released. Direct AgentService callers without a reporter retain the
            # silent terminal fallback below.
            try:
                await self._flush_pending_session_bind(request.context)
                failure_handler = getattr(request, "failure_handler", None)
                if callable(failure_handler):
                    request.failure_handled = True
                    try:
                        handled = failure_handler(error)
                        if inspect.isawaitable(handled):
                            await handled
                    except Exception:
                        logger.exception("Failed to report backend exception before Turn release")
                        await self._emit_exception_terminal_fallback(request)
                else:
                    await self._emit_exception_terminal_fallback(request)
            finally:
                self.release_runtime_turn(request.context)
            raise

    REOPEN_SECONDS = 30.0

    async def _resume_native(self, agent, request, gate):
        """Bound reopening, not execution. Stay in the ordinary Stop target task."""
        from core.native_dispatch_phase import backend_dispatch_attempted

        task = asyncio.current_task()
        expired = False

        def expire():
            nonlocal expired
            if not gate.runtime_started and backend_dispatch_attempted(request.context) is False:
                expired = task.cancel()

        timer = asyncio.get_running_loop().call_later(self.REOPEN_SECONDS, expire)
        try:
            await agent.handle_message(request)
        except asyncio.CancelledError:
            if expired and not prewrite_user_stop_requested(request.context):
                raise TimeoutError("Native conversation did not reopen") from None
            raise
        finally:
            timer.cancel()

    async def _emit_exception_terminal_fallback(self, request: AgentRequest) -> None:
        """Best-effort settlement for callers without a visible failure owner."""

        emit = getattr(self.controller, "emit_agent_message", None)
        if not callable(emit):
            return
        try:
            await emit(
                request.context,
                "result",
                "",
                is_error=True,
                level="silent",
                output=terminal_output_for(request),
            )
        except Exception:
            logger.debug("Failed to emit terminal result for backend exception", exc_info=True)

    async def clear_sessions(self, session_key: str) -> Dict[str, int]:
        cleared: Dict[str, int] = {}
        for name in list(self.agents.keys()):
            count = await self.clear_backend_sessions(name, session_key)
            if count:
                cleared[name] = count
        return cleared

    async def clear_backend_sessions(self, agent_name: str, session_key: str) -> int:
        agent = self.get(agent_name)
        runtime_key_getter = getattr(agent, "runtime_turn_keys_for_session_key", None)
        runtime_keys = runtime_key_getter(session_key) if callable(runtime_key_getter) else set()
        runtime_tokens = self._runtime_turn_tokens(runtime_keys, backend=agent.name)
        count = await agent.clear_sessions(session_key)
        for runtime_key, runtime_token in runtime_tokens.items():
            self.release_runtime_turn_key(runtime_key, runtime_token)
        return count

    def release_runtime_turns_for_backend(self, agent_name: str) -> None:
        runtime_tokens = self.runtime_turn_tokens_for_backend(agent_name)
        self.release_runtime_turn_tokens(runtime_tokens)

    def runtime_turn_tokens_for_backend(self, agent_name: str) -> dict[str, str]:
        agent = self.agents.get(agent_name)
        backend = agent.name if agent is not None else agent_name
        return {
            runtime_key: gate.token
            for runtime_key, gate in self._turn_gates.items()
            if gate.backend == backend and gate.token
        }

    def release_runtime_turn_tokens(self, runtime_tokens: dict[str, str]) -> None:
        for runtime_key, runtime_token in runtime_tokens.items():
            self.release_runtime_turn_key(runtime_key, runtime_token)

    async def handle_stop(self, agent_name: str, request: AgentRequest) -> bool:
        current_agent = self.get(agent_name)
        payload = getattr(request.context, "platform_specific", None) or {}
        stamped_key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip()
        runtime_key = stamped_key or self._runtime_turn_key(current_agent, request)
        gate = self._turn_gates.get(runtime_key)
        agent = gate.agent if gate is not None and gate.agent is not None else current_agent
        # The terminal can hand this same gate to a successor while Stop awaits the adapter.
        stop_token = gate.token if gate is not None else None
        # A Turn-scoped Stop must not adopt the successor's token. A restored
        # owner may have no local gate; its identity was checked at admission.
        expected = payload.get(AGENT_RUNTIME_TURN_TOKEN)
        if stop_token and expected and expected != stop_token and payload.get("turn_token"):
            request.stop_failure_reason = "runtime_owner_unavailable"
            return False
        if stop_token:
            self._stamp_runtime_turn(request, runtime_key, stop_token)
        handled = await agent.handle_stop(request)
        if (
            not handled
            and getattr(request, "stop_failure_reason", None) in STALE_STOP_REASONS
            and gate is not None
            and stop_token
            and gate.runtime_started
        ):
            # A stale Stop result proves only that this process-local gate no
            # longer owns a stoppable runtime.  It is not terminal evidence for
            # the durable Turn: ``not_active`` is consumed by the Turn control
            # receipt, while ``runtime_unavailable`` remains ambiguous.
            self.release_runtime_turn_key(runtime_key, stop_token)
        return handled

    def mark_runtime_turn_started(
        self,
        context: Any,
        *,
        activation_identity: RuntimeActivationIdentity | None = None,
    ) -> None:
        payload = getattr(context, "platform_specific", None) or {}
        runtime_key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip()
        runtime_token = str(payload.get(AGENT_RUNTIME_TURN_TOKEN) or "").strip()
        if not runtime_key or not runtime_token:
            return
        gate = self._turn_gates.get(runtime_key)
        if gate is None or gate.token != runtime_token:
            return
        if gate.runtime_started:
            return

        def commit_native_start() -> None:
            current_gate = self._turn_gates.get(runtime_key)
            if current_gate is not gate or gate.token != runtime_token or gate.runtime_started:
                return
            gate.runtime_started = True
            gate.activation_identity = activation_identity
            gate.liveness_probe = self._capture_backend_liveness(gate, context)
            gate.exit_failure_probe = self._capture_backend_exit_failure(gate, context)
            self._start_runtime_liveness_monitor(runtime_key, gate, runtime_token)
            manager = getattr(self.controller, "session_turns", None)
            schedule_native = (
                getattr(manager, "schedule_native_start", None)
                if manager is not None and hasattr(type(manager), "schedule_native_start")
                else None
            )
            if callable(schedule_native):
                schedule_native(
                    context,
                    backend=str(gate.backend or ""),
                    runtime_key=runtime_key,
                    runtime_turn_id=runtime_token,
                )
            else:
                bind_native = getattr(manager, "on_native_start", None)
                if callable(bind_native):
                    bind_native(
                        context,
                        backend=str(gate.backend or ""),
                        runtime_key=runtime_key,
                        runtime_turn_id=runtime_token,
                    )
            self._record_runtime_turn_start(
                gate,
                runtime_key=runtime_key,
                runtime_token=runtime_token,
            )

        activation_registry = self.activation_registry
        if activation_registry is None or activation_identity is None:
            commit_native_start()
            return
        committed = activation_registry.commit_if_current(
            activation_identity,
            commit_native_start,
        )
        if not committed.admitted:
            logger.info(
                "Ignoring native start from retired runtime generation: "
                "backend=%s resource=%s generation=%s",
                activation_identity.backend,
                activation_identity.resource_key,
                activation_identity.generation,
            )

    async def _flush_pending_session_bind(self, context: Any) -> None:
        flush = getattr(self.controller, "flush_session_bind", None)
        if not inspect.iscoroutinefunction(flush):
            return
        session_id_getter = getattr(self.controller, "_session_id_from_context", None)
        session_id = session_id_getter(context) if callable(session_id_getter) else None
        if not session_id:
            spec = getattr(context, "platform_specific", None) or {}
            target = spec.get("agent_session_target")
            if isinstance(target, dict) and target.get("id"):
                session_id = str(target["id"]).strip() or None
            elif isinstance(spec.get("agent_run_target"), dict) and spec["agent_run_target"].get("agent_session_id"):
                session_id = str(spec["agent_run_target"]["agent_session_id"]).strip() or None
        if session_id:
            await flush(session_id)

    @staticmethod
    def _record_runtime_turn_start(
        gate: "_RuntimeTurnGate",
        *,
        runtime_key: str,
        runtime_token: str,
    ) -> None:
        if gate.runtime_progress_token == runtime_token:
            return
        record_start = getattr(gate.agent, "record_runtime_turn_start", None)
        if callable(record_start):
            record_start(
                runtime_key=runtime_key,
                request=gate.request,
            )
        gate.runtime_progress_token = runtime_token

    def _capture_backend_liveness(
        self,
        gate: "_RuntimeTurnGate",
        context: Any,
    ) -> Callable[[], Optional[bool]]:
        capture = getattr(gate.agent, "capture_backend_liveness", None)
        if callable(capture):
            try:
                probe = capture(context)
                if callable(probe):
                    return probe
            except Exception:
                logger.debug(
                    "Failed to capture backend liveness for %s",
                    gate.backend,
                    exc_info=True,
                )
        return lambda: self.backend_alive(context, use_captured=False)

    @staticmethod
    def _capture_backend_exit_failure(
        gate: "_RuntimeTurnGate",
        context: Any,
    ) -> Callable[[], tuple[str, str] | None] | None:
        capture = getattr(gate.agent, "capture_backend_exit_failure", None)
        if callable(capture):
            try:
                probe = capture(context)
                if callable(probe):
                    return probe
            except Exception:
                logger.debug(
                    "Failed to capture backend exit diagnosis for %s",
                    gate.backend,
                    exc_info=True,
                )
        return None

    @staticmethod
    def _probe_backend_liveness(
        probe: Callable[[], Optional[bool]] | None,
    ) -> Optional[bool]:
        if probe is None:
            return None
        try:
            return probe()
        except Exception:
            logger.debug("Captured backend liveness probe raised", exc_info=True)
            return None

    def _start_runtime_liveness_monitor(
        self,
        runtime_key: str,
        gate: "_RuntimeTurnGate",
        runtime_token: str,
    ) -> None:
        existing = gate.liveness_task
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(
                self._monitor_runtime_liveness(runtime_key, runtime_token),
                name=f"agent-runtime-liveness:{gate.backend}:{runtime_key}",
            )
        except RuntimeError:
            # mark_runtime_turn_started is normally called on the controller loop.
            # A synchronous unit/stub caller has no runtime to supervise.
            return
        gate.liveness_task = task
        self._background_tasks.add(task)

        def _finished(finished: asyncio.Task) -> None:
            self._background_tasks.discard(finished)
            current = self._turn_gates.get(runtime_key)
            if current is not None and current.token == runtime_token and current.liveness_task is finished:
                current.liveness_task = None
            if finished.cancelled():
                return
            try:
                error = finished.exception()
            except asyncio.CancelledError:
                return
            if error is not None:
                logger.error(
                    "Runtime liveness monitor crashed for backend=%s runtime=%s: %r",
                    gate.backend,
                    runtime_key,
                    error,
                    exc_info=error,
                )

        task.add_done_callback(_finished)

    async def _monitor_runtime_liveness(self, runtime_key: str, runtime_token: str) -> None:
        """Turn a definitive owned-backend death into the normal terminal path.

        Age is deliberately absent. A live or unknown backend may run forever.
        Recovery requires the same runtime-key/token owner and two definitive
        ``False`` probes around a short grace period; a terminal event or newer
        turn changes the token and makes this monitor a no-op.
        """

        while True:
            await asyncio.sleep(self._liveness_probe_interval_seconds)
            gate = self._turn_gates.get(runtime_key)
            if gate is None or gate.token != runtime_token or not gate.runtime_started:
                return
            if gate.context is None or self._probe_backend_liveness(gate.liveness_probe) is not False:
                continue

            await asyncio.sleep(self._liveness_failure_grace_seconds)
            gate = self._turn_gates.get(runtime_key)
            if gate is None or gate.token != runtime_token or not gate.runtime_started:
                return
            context = gate.context
            if context is None or self._probe_backend_liveness(gate.liveness_probe) is not False:
                continue

            logger.error(
                "Accepted Agent turn lost its owned backend before terminal delivery "
                "(backend=%s runtime=%s)",
                gate.backend,
                runtime_key,
            )
            emit = getattr(self.controller, "emit_agent_message", None)
            if not callable(emit):
                logger.error(
                    "Cannot recover dead backend turn because the terminal emitter is unavailable "
                    "(backend=%s runtime=%s)",
                    gate.backend,
                    runtime_key,
                )
                continue
            try:
                output = (
                    terminal_output_for(gate.request)
                    if gate.request is not None
                    else terminal_turn_output()
                )
                diagnosis = None
                if gate.exit_failure_probe is not None:
                    try:
                        diagnosis = gate.exit_failure_probe()
                    except Exception:
                        logger.exception(
                            "Backend exit diagnosis failed for backend=%s runtime=%s",
                            gate.backend,
                            runtime_key,
                        )
                if diagnosis is not None:
                    from core.backend_failure import emit_backend_failure

                    diagnostic, display_text = diagnosis
                    await emit_backend_failure(
                        self.controller,
                        context,
                        gate.backend,
                        diagnostic,
                        display_text=display_text,
                        request=gate.request,
                        output=output,
                    )
                else:
                    await emit(
                        context,
                        "result",
                        "",
                        is_error=True,
                        level="silent",
                        output=output,
                        terminal_error=self._backend_exit_terminal_error,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                # Do not release only half of the ownership graph. Retrying the
                # idempotent terminal chokepoint is safer than freeing the runtime
                # gate while the Session sink or Run row may still be active.
                logger.exception(
                    "Failed to converge dead backend turn through terminal delivery "
                    "(backend=%s runtime=%s)",
                    gate.backend,
                    runtime_key,
                )
                continue
            return

    def runtime_turn_started(self, context: Any) -> bool:
        payload = getattr(context, "platform_specific", None) or {}
        runtime_key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip()
        runtime_token = str(payload.get(AGENT_RUNTIME_TURN_TOKEN) or "").strip()
        if not runtime_key or not runtime_token:
            return False
        gate = self._turn_gates.get(runtime_key)
        return bool(gate is not None and gate.token == runtime_token and gate.runtime_started)

    def runtime_turn_active(self, runtime_key: str) -> bool:
        """Whether a foreground turn holds or is queued on this backend runtime."""

        gate = self._turn_gates.get(str(runtime_key or "").strip())
        return bool(
            gate is not None
            and (gate.lock.locked() or self._lock_has_live_waiters(gate.lock))
        )

    @staticmethod
    def _lock_has_live_waiters(lock: asyncio.Lock) -> bool:
        """True when ``lock`` has at least one not-yet-cancelled queued waiter.

        ``asyncio.Lock.locked()`` reports only whether the lock is HELD, not whether
        coroutines are queued waiting for it — but acquiring a lock that is free yet
        has waiters still suspends. ``begin_agent_initiated_turn`` needs this signal
        to stay strictly non-blocking. ``_waiters`` is a CPython asyncio internal (a
        deque or ``None``); guarded with ``getattr`` so a future runtime that drops
        it degrades to "no waiters" instead of raising.
        """
        waiters = getattr(lock, "_waiters", None)
        if not waiters:
            return False
        return any(not w.cancelled() for w in waiters)

    async def begin_agent_initiated_turn(
        self,
        agent_name: str,
        context: Any,
        runtime_key: str,
        *,
        activation_identity: RuntimeActivationIdentity | None = None,
    ) -> Optional[str]:
        """Open a runtime-gate turn for backend output Avibe did NOT initiate.

        Claude Code (and any future backend that re-invokes its agent loop inside
        a persistent process) can start a fresh turn when a background task
        finishes or a ScheduleWakeup fires — WITHOUT Avibe sending a query. That
        output reaches the long-lived receiver with no turn open, so the outbound
        active-turn guard (``emit_matches_runtime_turn``) would drop every
        assistant/tool/result emit as a stale straggler. Open a turn here so the
        reply rides the same INBOUND chokepoint (session → ``running``) and
        OUTBOUND chokepoint (terminal result → idle/failed + persist + deliver +
        notify + gate release) as a user turn.

        Returns the fresh turn token when the gate was free and a turn was opened,
        else ``None`` when the gate is contended (a user turn holds OR is queued on
        it) — let that turn own the output; the agent-initiated emit then adopts its
        token instead.

        STRICTLY NON-BLOCKING: this runs ON the long-lived Claude receiver, which is
        the only reader of the SDK stream. An ``asyncio.Lock`` can be momentarily
        unlocked while it still has QUEUED WAITERS (a user turn that blocked on this
        gate while the previous turn held it, between that turn's release and the
        waiter resuming). In that window ``locked()`` is False, yet
        ``await acquire()`` would SUSPEND the receiver behind the queued user turn —
        and the receiver is what reads that turn's terminal result to release the
        gate, so the session would deadlock. So bail unless the gate is free AND has
        no live waiters; the ``acquire()`` below then completes synchronously
        without yielding, so no concurrent turn can slip in (Codex P1).
        """
        runtime_key = str(runtime_key or "").strip()
        if not runtime_key:
            return None
        gate = self._get_turn_gate(runtime_key)
        if gate.lock.locked() or self._lock_has_live_waiters(gate.lock):
            return None
        await gate.lock.acquire()
        opened_token: str | None = None

        def open_turn() -> None:
            nonlocal opened_token
            gate.token = uuid.uuid4().hex
            gate.backend = agent_name
            gate.agent = self.agents.get(agent_name)
            gate.runtime_progress_token = ""
            gate.context = context
            gate.request = None
            # The backend already produced output, so the turn is unambiguously
            # running; there is no queued-startup window.
            gate.runtime_started = True
            gate.activation_identity = activation_identity
            if context.platform_specific is None:
                context.platform_specific = {}
            context.platform_specific[AGENT_RUNTIME_TURN_KEY] = runtime_key
            context.platform_specific[AGENT_RUNTIME_TURN_TOKEN] = gate.token
            gate.liveness_probe = self._capture_backend_liveness(gate, context)
            gate.exit_failure_probe = self._capture_backend_exit_failure(gate, context)
            self._start_runtime_liveness_monitor(runtime_key, gate, gate.token)
            context.platform_specific[AGENT_TURN_TOKEN] = gate.token
            manager = getattr(self.controller, "session_turns", None)
            if manager is not None:
                try:
                    manager.on_running(context)
                except Exception:
                    logger.debug("on_running failed for agent-initiated turn", exc_info=True)
                register = getattr(manager, "register_agent_initiated_turn", None)
                if callable(register):
                    try:
                        register(context)
                    except Exception:
                        logger.warning("register_agent_initiated_turn failed", exc_info=True)
            self._record_runtime_turn_start(
                gate,
                runtime_key=runtime_key,
                runtime_token=gate.token,
            )
            opened_token = gate.token

        activation_registry = self.activation_registry
        if activation_registry is None or activation_identity is None:
            open_turn()
        else:
            committed = activation_registry.commit_if_current(
                activation_identity,
                open_turn,
            )
            if not committed.admitted:
                gate.lock.release()
                return None
        return opened_token

    def release_runtime_turn(self, context: Any) -> None:
        payload = getattr(context, "platform_specific", None) or {}
        runtime_key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip()
        runtime_token = str(payload.get(AGENT_RUNTIME_TURN_TOKEN) or "").strip()
        if not runtime_key or not runtime_token:
            return
        gate = self._turn_gates.get(runtime_key)
        if gate is None or gate.token != runtime_token:
            return
        manager = getattr(self.controller, "session_turns", None)
        bind_terminal = getattr(manager, "on_native_terminal", None)
        try:
            if callable(bind_terminal):
                try:
                    bind_terminal(context, outcome="terminal")
                except Exception:
                    logger.exception(
                        "native terminal ownership reconciliation failed after output delivery"
                    )
        finally:
            self.release_runtime_turn_key(runtime_key, runtime_token)

    def reserve_close_after_teardown(
        self, context: Any
    ) -> tuple[str, str, asyncio.Task | None] | bool | None:
        """Hold the completed turn's gate while its disposable runtime is closed.

        An already queued successor takes priority and retains the runtime.
        Otherwise the reservation prevents a newly arriving successor from
        starting during asynchronous backend teardown.
        """
        payload = getattr(context, "platform_specific", None) or {}
        runtime_key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip()
        runtime_token = str(payload.get(AGENT_RUNTIME_TURN_TOKEN) or "").strip()
        gate = self._turn_gates.get(runtime_key)
        if not runtime_key or not runtime_token or gate is None or gate.token != runtime_token:
            return None
        if self._lock_has_live_waiters(gate.lock):
            self.release_runtime_turn(context)
            return False
        manager = getattr(self.controller, "session_turns", None)
        bind_terminal = getattr(manager, "on_native_terminal", None)
        try:
            if callable(bind_terminal):
                bind_terminal(context, outcome="terminal")
        except Exception:
            logger.exception("native terminal ownership reconciliation failed before close-after")
            self.release_runtime_turn_key(runtime_key, runtime_token)
            return False
        has_successor = getattr(manager, "has_close_after_successor", None)
        if callable(has_successor):
            session_id = str(payload.get("agent_session_id") or "").strip()
            completed_turn_id = str(payload.get("turn_token") or "").strip()
            try:
                if has_successor(session_id, completed_turn_id):
                    self.release_runtime_turn_key(runtime_key, runtime_token)
                    return False
            except Exception:
                logger.exception("durable successor check failed before close-after")
                self.release_runtime_turn_key(runtime_key, runtime_token)
                return False
        reservation = f"close-after:{uuid.uuid4().hex}"
        turn_task = gate.task
        self.release_runtime_turn_key(runtime_key, runtime_token, reserve_token=reservation)
        return runtime_key, reservation, turn_task

    async def reserve_idle_close_after_teardown(
        self, runtime_key: str
    ) -> tuple[str, str, None] | bool:
        """Reserve an idle runtime before detached close-after teardown.

        The uncontended acquire completes without yielding. If a successor owns
        or is queued on the gate, leave it untouched rather than stop its runtime.
        """
        runtime_key = str(runtime_key or "").strip()
        if not runtime_key:
            return False
        gate = self._get_turn_gate(runtime_key)
        if gate.lock.locked() or self._lock_has_live_waiters(gate.lock) or gate.token:
            return False
        await gate.lock.acquire()
        reservation = f"close-after:{uuid.uuid4().hex}"
        gate.token = reservation
        return runtime_key, reservation, None

    def release_runtime_turn_key(
        self,
        runtime_key: str,
        runtime_token: str | None = None,
        *,
        reserve_token: str | None = None,
    ) -> None:
        runtime_key = str(runtime_key or "").strip()
        if not runtime_key:
            return
        gate = self._turn_gates.get(runtime_key)
        if gate is None:
            return
        if runtime_token is not None and gate.token != runtime_token:
            return
        liveness_task = gate.liveness_task
        gate.liveness_task = None
        gate.token = reserve_token or ""
        gate.backend = ""
        gate.runtime_started = False
        gate.runtime_progress_token = ""
        gate.agent = None
        gate.task = None
        gate.context = None
        gate.request = None
        gate.activation_identity = None
        gate.liveness_probe = None
        gate.exit_failure_probe = None
        if liveness_task is not None and not liveness_task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if liveness_task is not current:
                liveness_task.cancel()
        if gate.lock.locked() and reserve_token is None:
            gate.lock.release()

    async def force_cancel_backend_turns(self, backend: str) -> None:
        """Cancel every foreground owner and emit a terminal outcome before cutover."""
        await self._force_cancel_turns(lambda gate: gate.backend == backend)

    async def force_end_runtime_work(
        self,
        backend: str,
        *,
        base_session_ids: set[str],
        activation_identities: Iterable[Optional[RuntimeActivationIdentity]],
        reason: str = SETTLED_BY_BACKEND_REFRESH,
        agent: Optional[BaseAgent] = None,
    ) -> None:
        """Interrupt the work of a runtime the service stops itself.

        The scoped form of a forced backend refresh: the named sessions' turns
        and the Activities started under ``activation_identities`` (the
        stopping processes') settle with ``reason``'s notice (a runtime update,
        or the backend disabled), and every other session keeps running.

        ``agent`` is the agent instance whose runtime stops. A Session whose
        running turn another instance holds is left alone: after a backend is
        enabled again, a disabled agent's retried stop names Sessions whose
        next turn may already run on the new agent.
        """
        # Only the turns running now: a session's next turn, admitted while the
        # release below awaits, runs elsewhere and is not this runtime's work.
        gates = [
            gate
            for gate in self._turn_gates.values()
            if gate.token
            and gate.backend == backend
            and getattr(gate.request, "base_session_id", None) in base_session_ids
        ]
        if agent is not None:
            base_session_ids = set(base_session_ids) - {
                gate.request.base_session_id for gate in gates if gate.agent is not None and gate.agent is not agent
            }
            gates = [gate for gate in gates if gate.agent is None or gate.agent is agent]
        tokens = {gate.token for gate in gates}
        manager = getattr(self.controller, "session_turns", None)
        release = getattr(manager, "release_for_backend_refresh", None)
        if callable(release) and base_session_ids:
            await release(backend=backend, base_session_ids=set(base_session_ids), settled_by=reason)
        await self._force_cancel_turns(lambda gate: gate.token in tokens)
        self.force_end_activation_activities(backend, activation_identities, reason=reason)

    async def _force_cancel_turns(self, owns: Callable[["_RuntimeTurnGate"], bool]) -> None:
        owned = [
            (runtime_key, gate, gate.token)
            for runtime_key, gate in self._turn_gates.items()
            if gate.token and owns(gate)
        ]
        tasks = {
            gate.task
            for _runtime_key, gate, _token in owned
            if gate.task is not None and not gate.task.done()
        }
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=2.0)
        tidies = {
            gate.cancel_tidy_task
            for _runtime_key, gate, _token in owned
            if gate.cancel_tidy_task is not None and not gate.cancel_tidy_task.done()
        }
        if tidies:
            await asyncio.wait(tidies, timeout=2.0)
        emit = getattr(self.controller, "emit_agent_message", None)
        for runtime_key, gate, token in owned:
            if gate.token != token:
                continue
            context = gate.context
            if context is not None and callable(emit):
                try:
                    await emit(
                        context,
                        "result",
                        "",
                        is_error=True,
                        level="silent",
                        output=terminal_turn_output(),
                    )
                except Exception:
                    logger.debug("Failed to settle forced backend turn %s", runtime_key, exc_info=True)
            self.release_runtime_turn_key(runtime_key, token)

    def emit_matches_runtime_turn(self, context: Any) -> bool:
        payload = getattr(context, "platform_specific", None) or {}
        runtime_key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip()
        runtime_token = str(payload.get(AGENT_RUNTIME_TURN_TOKEN) or "").strip()
        if not runtime_key or not runtime_token:
            return True
        return self.runtime_turn_is_current(runtime_key, runtime_token)

    def runtime_turn_is_current(self, runtime_key: str, runtime_token: str) -> bool:
        gate = self._turn_gates.get(runtime_key)
        return gate is not None and gate.token == runtime_token

    def backend_alive(
        self,
        context: Any,
        *,
        use_captured: bool = True,
    ) -> Optional[bool]:
        """Resolve the backend for this turn (via its runtime gate) and ask it
        whether it is still alive. Returns ``None`` when the backend is unknown
        or has no probe — callers treat ``None`` as alive (no false alarm)."""
        payload = getattr(context, "platform_specific", None) or {}
        runtime_key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip()
        gate = self._turn_gates.get(runtime_key) if runtime_key else None
        runtime_token = str(payload.get(AGENT_RUNTIME_TURN_TOKEN) or "").strip()
        if (
            use_captured
            and gate is not None
            and runtime_token
            and gate.token == runtime_token
            and getattr(gate, "runtime_started", False)
        ):
            return self._probe_backend_liveness(
                getattr(gate, "liveness_probe", None)
            )
        backend = gate.backend if gate else None
        agent = getattr(gate, "agent", None) if gate is not None else None
        if agent is None and backend:
            agent = self.agents.get(backend)
        if agent is None:
            return None
        probe = getattr(agent, "backend_alive", None)
        if not callable(probe):
            return None
        try:
            return probe(context)
        except Exception:
            logger.debug("backend_alive probe raised for %s", backend, exc_info=True)
            return None

    def _get_turn_gate(self, runtime_key: str) -> "_RuntimeTurnGate":
        if runtime_key not in self._turn_gates:
            self._turn_gates[runtime_key] = _RuntimeTurnGate()
        return self._turn_gates[runtime_key]

    @staticmethod
    def _runtime_turn_key(agent: BaseAgent, request: AgentRequest) -> str:
        runtime_key = getattr(agent, "runtime_turn_key", None)
        if callable(runtime_key):
            return runtime_key(request)
        return (
            str(getattr(request, "composite_session_id", "") or "").strip()
            or str(getattr(request, "base_session_id", "") or "").strip()
            or "default"
        )

    def _runtime_turn_tokens(self, runtime_keys: set[str], *, backend: str | None = None) -> dict[str, str]:
        tokens = {}
        for runtime_key in runtime_keys:
            gate = self._turn_gates.get(runtime_key)
            if gate is None or not gate.token:
                continue
            if backend is not None and gate.backend != backend:
                continue
            tokens[runtime_key] = gate.token
        return tokens

    @staticmethod
    def _stamp_runtime_turn(request: AgentRequest, runtime_key: str, runtime_token: str) -> None:
        if request.context.platform_specific is None:
            request.context.platform_specific = {}
        request.context.platform_specific[AGENT_RUNTIME_TURN_KEY] = runtime_key
        request.context.platform_specific[AGENT_RUNTIME_TURN_TOKEN] = runtime_token
        if request.context.platform_specific.get(AGENT_TURN_TOKEN):
            return
        request.context.platform_specific[AGENT_TURN_TOKEN] = runtime_token

    async def _begin_turn_status(self, context: Any) -> None:
        """Run turn-start status work at the real start of the turn.

        Claims the shared per-turn trigger id (so the dispatcher's consolidated
        bubble key points at THIS turn) and posts the initial "starting" status
        bubble. Both are best-effort: a controller without these hooks, or a
        bubble failure, must not break the turn. The bubble is awaited inline so
        it exists before the backend's first process emit can edit it.
        """
        update_thread_message_id = getattr(self.controller, "update_thread_message_id", None)
        if callable(update_thread_message_id):
            try:
                update_thread_message_id(context)
            except Exception:
                logger.debug("update_thread_message_id failed at turn start", exc_info=True)
        await self._emit_staged_harness_prompt(context)
        dispatcher = getattr(self.controller, "message_dispatcher", None)
        begin_status_bubble = getattr(dispatcher, "begin_status_bubble", None) if dispatcher else None
        if callable(begin_status_bubble):
            try:
                await begin_status_bubble(context)
            except Exception:
                logger.debug("begin_status_bubble failed at turn start", exc_info=True)

    def _status_bubble_key(self, context: Any) -> Optional[str]:
        key = getattr(getattr(self.controller, "message_dispatcher", None), "status_key_for_context", None)
        return key(context) if callable(key) else None

    async def _retire_status_bubble(self, context: Any, key: str) -> None:
        """Take back the bubble of a Turn that ended before it had a runtime."""
        try:
            await self.controller.message_dispatcher.finish_prewrite_stop_surfaces(context, consolidated_key=key)
        except Exception:
            logger.debug("Failed to retire the status bubble of an ended wait", exc_info=True)

    async def _wait_for_show_checkpoint(self, context: Any) -> None:
        """Wait for the Session's PRE_TURN Show checkpoint, if one is queued."""

        service = getattr(self.controller, "show_git_checkpoint_service", None)
        wait = getattr(service, "wait_for_turn_start", None)
        session_id_from_context = getattr(self.controller, "_session_id_from_context", None)
        if not callable(wait) or not callable(session_id_from_context):
            return
        session_id = session_id_from_context(context)
        if session_id:
            await wait(session_id)

    async def _emit_staged_harness_prompt(self, context: Any) -> None:
        """Echo a staged Harness prompt into its IM conversation at turn start.

        The turn pipeline stages the prompt (``HARNESS_PROMPT_ECHO_SPEC_KEY``); it is
        sent from here so the channel sees it only once this turn owns the runtime
        gate — never while it is still queued behind another turn, and never for a
        turn cancelled before it ran. Popped so a retry cannot post it twice, and
        emitted before the status bubble so the order stays trigger -> work -> result.
        Best-effort and time-bounded: the dispatcher owns the gates, and neither a
        failed nor a slow echo may break or stall the turn.
        """
        spec = getattr(context, "platform_specific", None)
        if not isinstance(spec, dict):
            return
        text = spec.pop(HARNESS_PROMPT_ECHO_SPEC_KEY, None)
        if not text:
            return
        dispatcher = getattr(self.controller, "message_dispatcher", None)
        emit = getattr(dispatcher, "emit_harness_prompt", None)
        if not callable(emit):
            return
        try:
            # This await holds the runtime gate (see ``_begin_turn_status``), so an
            # unbounded send would let a degraded IM transport delay the background
            # task itself and every turn queued behind it for the adapter's full
            # request budget. The staged text is already popped, so a timeout drops
            # this one echo rather than deferring it into a later turn.
            await asyncio.wait_for(
                emit(context, text),
                timeout=HARNESS_PROMPT_ECHO_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.debug("harness prompt echo timed out at turn start; turn continues")
        except Exception:
            logger.debug("harness prompt echo failed at turn start", exc_info=True)

    @staticmethod
    async def _finish_unhanded_indicator(
        indicator: Any,
        request: AgentRequest,
        queued_reaction_task: Optional[asyncio.Task],
    ) -> None:
        """Finish an indicator whose turn exited before hand-off to its gate."""

        if queued_reaction_task is not None:
            try:
                await queued_reaction_task
            except BaseException:
                pass
        elif getattr(request, "processing_indicator", None) is None:
            return
        if indicator is None:
            return
        try:
            # Pass the request (not the handle) so finish() clears BOTH the
            # handle and the flat request.ack_reaction_* / typing fields.
            await indicator.finish(request)
        except Exception:
            logger.debug("Failed to finish processing indicator before hand-off", exc_info=True)

    def _track_processing_indicator_turn(self, request: AgentRequest) -> None:
        handle = getattr(request, "processing_indicator", None)
        if handle is None:
            return
        service = getattr(self.controller, "processing_indicator", None)
        track = getattr(service, "track_turn", None)
        if callable(track):
            track(request.context, request)

    async def refresh_runtime_config(self, agent_name: str, runtime_config: Any) -> bool:
        """Refresh a backend's live runtime state from the latest config.

        Backend adapters own their cached transports/sessions, so the service
        centralizes dispatch while adapters decide how to apply the new
        runtime config. Returns ``False`` when the backend is not registered or
        does not expose the refresh contract.
        """
        agent = self.agents.get(agent_name)
        if agent is None:
            return False
        refresh = getattr(agent, "refresh_runtime_config", None)
        if not callable(refresh):
            return False
        runtime_tokens = self.runtime_turn_tokens_for_backend(agent.name)
        try:
            await refresh(runtime_config)
            return True
        finally:
            self.release_runtime_turn_tokens(runtime_tokens)


@dataclass
class _RuntimeTurnGate:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    token: str = ""
    backend: str = ""
    runtime_started: bool = False
    runtime_progress_token: str = ""
    agent: BaseAgent | None = None
    task: asyncio.Task | None = None
    context: Any = None
    request: AgentRequest | None = None
    activation_identity: RuntimeActivationIdentity | None = None
    liveness_probe: Callable[[], Optional[bool]] | None = None
    exit_failure_probe: Callable[[], tuple[str, str] | None] | None = None
    cancel_tidy_task: asyncio.Task | None = None
    liveness_task: asyncio.Task | None = None
