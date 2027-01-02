"""Message routing and Agent communication handlers"""

import asyncio
import logging
import inspect
from dataclasses import replace
from typing import Any, List, Optional, Tuple

from config.v2_settings import BotRoute
from core.audio_asr import (
    AudioTranscript,
    append_audio_transcripts_to_message,
    format_audio_transcript_echo,
)
from core.agent_input import AgentInputMetadata, OwnerReply, harness_hints, harness_label, harness_members, is_voice_input, is_workbench_owner
from core.input_source import IM_PLATFORMS, source_label
from core.closing_slip import NET
from core.backend_failure import (
    CONTINUE_ON_VIBEY_NEXT_STEP,
    emit_backend_failure,
    harness_run_identity,
    output_with_next_step,
)
from core.folder_health import read_folder
from core.handlers.inbound_attachments import InboundAttachmentMaterializer, finish_attachment_cleanup
from core.delivery_target import routed_delivery_context
from core.message_output import HARNESS_PROMPT_ECHO_SPEC_KEY
from core.session_handoff import BACKEND_HANDOFF_TURN_KEY
from core.message_context import (
    bound_bot_handle,
    implicit_scheduled_agent,
    resolve_context_platform,
    resolve_context_thread_id,
)
from core.delivery_evidence import DeliveryEvidence
from core.native_dispatch_phase import (
    DISPATCH_PHASE_PREWRITE,
    mark_prewrite_input_retired,
    mark_prewrite_recovery_required,
    set_dispatch_phase,
)
from modules.agents.base import AgentRequest
from modules.agents.catalog import AGENT_BACKENDS, NATIVE_CLI_BACKENDS, display_name_for_backend, is_agent_backend
from modules.im import MessageContext
from modules.im.base import FileAttachment

from .base import BaseHandler, _ROOM_STOP_STATE

logger = logging.getLogger(__name__)

SUBAGENT_REACTION_EMOJI = "🤖"


class _EmptyDelivery(ValueError):
    """No amount of retrying can deliver an empty native input."""


def _uses_namespaced_subagent_session(backend: Optional[str]) -> bool:
    """Native CLI backends whose subagents run under a namespaced session/process."""
    return bool(backend) and backend in NATIVE_CLI_BACKENDS and backend != "opencode"


def _target_agent_variant(value: Any, backend: Optional[str], agent_name: Optional[str] = None) -> Optional[str]:
    if value is None:
        return None
    variant = str(value).strip()
    if not variant:
        return None
    sentinel_values = {"default", *AGENT_BACKENDS}
    if backend:
        sentinel_values.add(str(backend).strip())
    if agent_name:
        sentinel_values.add(str(agent_name).strip())
    return None if variant in sentinel_values else variant


class MessageHandler(BaseHandler):
    """Handles message routing and Claude communication"""

    TURN_SOURCE_HUMAN = "human"
    TURN_SOURCE_SCHEDULED = "scheduled"

    def __init__(self, controller):
        """Initialize with reference to main controller"""
        super().__init__(controller)
        from .im_delivery import ChannelNames

        self._channel_names = ChannelNames()
        self.session_manager = controller.session_manager
        self.session_handler = None  # Will be set after creation
        self.receiver_tasks = controller.receiver_tasks

    def set_session_handler(self, session_handler):
        """Set reference to session handler"""
        self.session_handler = session_handler

    async def handle_user_message(
        self,
        context: MessageContext,
        message: str,
        *,
        lifecycle_snapshot: object | None = None,
    ):
        """Process regular human-originated messages and route to configured agent."""
        await self._handle_turn(
            context,
            message,
            source=self.TURN_SOURCE_HUMAN,
            lifecycle_snapshot=lifecycle_snapshot,
        )

    async def handle_scheduled_message(
        self,
        context: MessageContext,
        message: str,
        parsed_session_key=None,
        *,
        lifecycle_snapshot: object | None = None,
    ):
        """Process a scheduler-originated turn through the shared turn pipeline."""
        if parsed_session_key is not None:
            payload = dict(context.platform_specific or {})
            payload["parsed_session_key"] = parsed_session_key
            context.platform_specific = payload
        return await self._handle_turn(
            context,
            message,
            source=self.TURN_SOURCE_SCHEDULED,
            lifecycle_snapshot=lifecycle_snapshot,
        )

    async def _prepare_turn_context(self, context: MessageContext, source: str) -> MessageContext:
        payload = dict(context.platform_specific or {})
        payload["turn_source"] = source
        context.platform_specific = payload
        prepared = await self._get_im_client(context).prepare_turn_context(context, source)
        prepared_payload = dict(prepared.platform_specific or {})
        prepared_payload["turn_source"] = source
        prepared.platform_specific = prepared_payload
        return prepared

    @staticmethod
    def _processed_message_dedup_keys(
        context: MessageContext,
        thread_id: str,
        message_id: str,
    ) -> tuple[str, str, str]:
        """Namespace native event ids before claiming the cross-platform dedup record."""

        payload = context.platform_specific if isinstance(context.platform_specific, dict) else {}
        platform = context.platform or payload.get("platform")
        if not isinstance(platform, str) or not platform:
            return str(context.channel_id), thread_id, message_id
        prefix = f"im:{platform}:"
        return f"{prefix}{context.channel_id}", f"{prefix}{thread_id}", f"{prefix}{message_id}"

    def _claimed_before_dedup_namespacing(
        self,
        dedup_keys: tuple[str, str, str],
        legacy_keys: tuple[str, str, str],
    ) -> bool:
        """Honor dedup rows a previous version wrote without the platform prefix.

        A runtime that processed an IM event before namespaced keys shipped stored
        the raw native ids. When the platform redelivers such an event after the
        upgrade — a Slack event that ran but was never acked, a Socket Mode
        reconnect — the namespaced lookup misses and the turn would be dispatched
        a second time. This check is read-only: the claim below always uses the
        namespaced key, so legacy rows are neither written nor migrated. They age
        out with the existing per-thread dedup retention.
        """

        if dedup_keys == legacy_keys:
            return False
        checker = getattr(self.sessions, "is_message_already_processed", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(*legacy_keys))
        except Exception:
            logger.debug(
                "Legacy dedup lookup failed; continuing with the namespaced claim",
                exc_info=True,
            )
            return False

    async def _handle_turn(
        self,
        context: MessageContext,
        message: str,
        *,
        source: str,
        lifecycle_snapshot: object | None = None,
    ) -> Optional[str]:
        """Shared turn-processing pipeline used by both human and scheduled turns."""
        processing_indicator = None
        request: AgentRequest | None = None
        dispatch_evidence = set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        # Tracks whether we actually dispatched an agent turn (whose reply
        # streams in asynchronously). If we leave this method WITHOUT having
        # dispatched — early returns, missing/disabled backend, errors — no
        # async result is coming, so the ``finally`` releases any streaming SSE
        # waiter for this turn instead of leaving it open until the timeout.
        agent_dispatched = False
        attachment_lease = None
        try:
            is_human = source == self.TURN_SOURCE_HUMAN
            durable_delivery_owned = bool(
                (context.platform_specific or {}).get("delivery_ids")
            )
            delivery_manager = getattr(self.controller, "session_turns", None)
            durable_ingress_enabled = bool(
                is_human
                and callable(getattr(delivery_manager, "deliver", None))
            )
            control_message = self._get_control_message(context, message) if is_human else message

            # Record user activity for auto-update idle detection
            if is_human and hasattr(self.controller, "update_checker"):
                self.controller.update_checker.record_activity()

            if (
                durable_ingress_enabled
                and not durable_delivery_owned
                and await asyncio.to_thread(self._is_duplicate_human_delivery, context)
            ):
                return None

            active_thread_id = resolve_context_thread_id(context) or context.thread_id
            inline_stop = is_human and not durable_delivery_owned and active_thread_id and control_message.strip().lower() in {"stop", "/stop"}
            if (not durable_delivery_owned and (is_human or implicit_scheduled_agent(context))
                    and resolve_context_platform(context) not in {"", "avibe"}):
                handle = await asyncio.to_thread(bound_bot_handle, context, self._get_settings_manager(context))
                if handle:
                    if inline_stop:
                        await self.controller.command_handler.handle_partner_stop(context, handle)
                        return None
                    if not durable_ingress_enabled or not context.message_id:
                        raise BotRoute("bot_route")
                    if not message.strip() and not context.files:
                        return None
                    try:
                        await self._deliver_bot_input(context, handle, message)
                    except Exception:
                        # Even a failed admission must never emit an Agent error into this room.
                        context.resolve_inbound(received=False)
                        logger.exception("Failed to deliver IM input to Bot %s", handle)
                    return None

            # If message is empty AND no files attached (e.g., user just @mentioned bot without text),
            # trigger the /start command instead of sending empty message to agent
            has_files = bool(context.files)
            internal_vibey_resume = bool(
                (context.platform_specific or {}).get("vibey_resume") is True
            )
            if (not message or not message.strip()) and not has_files and not internal_vibey_resume:
                if is_human:
                    await self.controller.command_handler.handle_start(context, "")
                return None

            if (
                is_human
                and not durable_delivery_owned
                and not durable_ingress_enabled
            ):
                if not self._claim_native_human_event(context):
                    return None

            if is_human and not durable_delivery_owned and not has_files:
                maybe_consume_setup_reply = getattr(self.controller.agent_auth_service, "maybe_consume_setup_reply", None)
                if callable(maybe_consume_setup_reply):
                    kwargs = {}
                    if durable_ingress_enabled:
                        kwargs["claim_native_event"] = lambda: self._claim_native_human_event(
                            context
                        )
                    consumed = await maybe_consume_setup_reply(
                        context,
                        control_message,
                        **kwargs,
                    )
                    if consumed:
                        return None

            # Skip automatic cleanup; receiver tasks are retained until shutdown

            if inline_stop:
                if durable_ingress_enabled and not self._claim_native_human_event(
                    context
                ):
                    return None
                if await self._handle_inline_stop(context):
                    return None

            if not self.session_handler:
                raise RuntimeError("Session handler not initialized")

            context = await self._prepare_turn_context(context, source)
            set_dispatch_phase(
                context,
                DISPATCH_PHASE_PREWRITE,
                evidence=dispatch_evidence,
            )

            # Durable Deliveries materialize their Message only after exact native
            # acceptance. Legacy direct turns still mirror at this boundary.
            if not durable_delivery_owned and not durable_ingress_enabled:
                if source == self.TURN_SOURCE_HUMAN:
                    from core.message_mirror import mirror_inbound_async

                    await mirror_inbound_async(context, control_message)
                else:
                    from core.message_mirror import mirror_harness_inbound_async

                    await mirror_harness_inbound_async(context, message)

            base_session_id, working_path, composite_key = self.session_handler.get_session_info(context, source=source)
            payload = dict(context.platform_specific or {})
            payload["turn_source"] = source
            payload["turn_base_session_id"] = base_session_id
            payload["scheduled_anchor_required"] = self.session_handler.should_allocate_scheduled_anchor(
                context, source=source
            )
            context.platform_specific = payload

            reply_anchor_base_session_id = payload.get("reply_anchor_base_session_id")
            if reply_anchor_base_session_id and reply_anchor_base_session_id != base_session_id:
                await asyncio.to_thread(
                    self.session_handler.alias_session_base,
                    context,
                    source_base_session_id=reply_anchor_base_session_id,
                    alias_base_session_id=base_session_id,
                    clear_source=False,
                )
            settings_key = self._get_settings_key(context)
            session_key = self._get_session_key(context)

            # NOTE: claiming the thread's current message_id (the dispatcher's
            # per-turn bubble trigger) and posting the "starting" status bubble
            # now happen in AgentService.handle_message, AFTER the runtime gate
            # is acquired — i.e. when this turn actually STARTS rather than while
            # it is queued behind an in-flight turn. This keeps a queued turn
            # from hijacking the running turn's bubble key or posting a premature
            # bubble.

            platform_payload = context.platform_specific or {}
            resolved_target = platform_payload.get("agent_run_target")
            resolved_target = resolved_target if isinstance(resolved_target, dict) else {}
            platform_name = context.platform or platform_payload.get("platform")
            routing = (
                None
                if platform_name == "avibe" and resolved_target
                else self._get_settings_manager(context).get_channel_routing(settings_key)
            )
            requested_vibe_agent = platform_payload.get("vibe_agent_name")
            requested_vibe_agent_id = platform_payload.get("vibe_agent_id")
            session_target = platform_payload.get("agent_session_target")
            scope_agent_name = getattr(routing, "agent_name", None) if routing else None
            durable_agent_identity = bool(requested_vibe_agent_id or scope_agent_name)
            if not requested_vibe_agent_id and isinstance(session_target, dict):
                requested_vibe_agent_id = session_target.get("agent_id")
            if not requested_vibe_agent and isinstance(session_target, dict):
                requested_vibe_agent = session_target.get("agent_name")
            if isinstance(session_target, dict) and (
                session_target.get("agent_id") or session_target.get("agent_name")
            ):
                durable_agent_identity = True
            if not requested_vibe_agent:
                requested_vibe_agent = resolved_target.get("agent_name")
            if not requested_vibe_agent_id:
                requested_vibe_agent_id = resolved_target.get("agent_id")
            if resolved_target and (
                resolved_target.get("agent_id") or resolved_target.get("agent_name")
            ):
                durable_agent_identity = True
            session_agent_backend = (
                str(session_target["agent_backend"])
                if isinstance(session_target, dict) and session_target.get("agent_backend")
                else None
            )
            if not session_agent_backend and resolved_target.get("agent_backend"):
                session_agent_backend = str(resolved_target["agent_backend"])
            if resolved_target.get("agent_session_id"):
                # The concrete persisted target owns outward delivery. Resolve
                # this before the backend guard below: existing sessions already
                # carry a backend, so the fallback anchor lookup is intentionally
                # skipped for them.
                platform_payload["suppress_delivery"] = (
                    resolved_target.get("visibility") == "background"
                )
                context.platform_specific = platform_payload
            # Pin an EXISTING thread to its OWN backend. avibe carries the session
            # row in ``agent_session_target``; IM/CLI turns don't, so look up the
            # thread's (scope, anchor) row and adopt its agent/backend. A thread
            # keeps its backend for life — a scope-level backend change only affects
            # NEWLY created threads, never established ones. Falls through to channel
            # routing when no row exists yet (a new thread).
            if not isinstance(session_target, dict) and not requested_vibe_agent and not session_agent_backend:
                finder = getattr(self.sessions, "find_session_for_anchor", None)
                existing_thread = None
                if callable(finder):
                    try:
                        existing_thread = finder(session_key, base_session_id)
                    except Exception:
                        logger.debug("find_session_for_anchor failed; falling back to routing", exc_info=True)
                if existing_thread:
                    existing_agent_id = existing_thread.get("agent_id")
                    existing_agent_name = existing_thread.get("agent_name")
                    requested_vibe_agent_id = existing_agent_id or requested_vibe_agent_id
                    requested_vibe_agent = existing_agent_name or requested_vibe_agent
                    if existing_agent_id or existing_agent_name:
                        durable_agent_identity = True
                    session_agent_backend = existing_thread.get("agent_backend") or session_agent_backend
                    # Scope is only placement. A persisted session's visibility is
                    # the single outward-delivery gate, including ordinary IM turns
                    # after an agent promotes or backgrounds the session via CLI/API.
                    platform_payload["suppress_delivery"] = (
                        existing_thread.get("visibility") == "background"
                    )
                    context.platform_specific = platform_payload
            resolve_vibe_agent = getattr(self.controller, "resolve_vibe_agent_for_context", None)
            vibe_agent = None
            if (requested_vibe_agent_id or requested_vibe_agent) and callable(resolve_vibe_agent):
                resolve_kwargs = {
                    "override_agent_name": requested_vibe_agent,
                    "required": durable_agent_identity,
                }
                if requested_vibe_agent_id:
                    resolve_kwargs["override_agent_id"] = requested_vibe_agent_id
                vibe_agent = resolve_vibe_agent(context, **resolve_kwargs)
            elif callable(resolve_vibe_agent) and (
                durable_agent_identity or not session_agent_backend
            ):
                vibe_agent = resolve_vibe_agent(context, required=durable_agent_identity)
            if vibe_agent:
                agent_name = vibe_agent.backend
            elif session_agent_backend:
                agent_name = session_agent_backend
            else:
                agent_name = self.controller.resolve_agent_for_context(context)

            # Check for routing-based agent to maintain session key consistency
            # This ensures session IDs match between MessageHandler and SessionHandler
            routing_agent = None
            if routing:
                if agent_name == "opencode":
                    routing_agent = getattr(routing, "opencode_agent", None)
                elif agent_name == "claude":
                    routing_agent = getattr(routing, "claude_agent", None)
                elif agent_name == "codex":
                    routing_agent = getattr(routing, "codex_agent", None)
                elif agent_name == "antigravity":
                    routing_agent = getattr(routing, "antigravity_agent", None)
            if not routing_agent and agent_name in AGENT_BACKENDS:
                routing_agent = _target_agent_variant(
                    resolved_target.get("agent_variant"),
                    agent_name,
                    resolved_target.get("agent_name"),
                )

            from config.v2_settings import routing_model_for_backend, routing_reasoning_effort_for_backend

            has_session_target = isinstance(session_target, dict) or bool(resolved_target.get("agent_session_id"))
            scope_model_override = (
                None if has_session_target else routing_model_for_backend(routing, agent_name)
            )
            scope_reasoning_override = (
                None if has_session_target else routing_reasoning_effort_for_backend(routing, agent_name)
            )

            # A workbench Chat session carries the user's explicit per-session
            # agent / model / effort picks in ``agent_session_target`` (the Chat
            # header cascade writes them onto the session row, and the dispatch
            # layer copies the row here). Those are the highest-precedence
            # override for this turn — above channel-routing scope overrides and
            # the VibeAgent's own defaults — otherwise the header's model /
            # effort picker would be cosmetic: persisted and displayed but never
            # actually routed to the backend.
            from core.agent_session_context import session_model_settings

            # What the Session inherits where its row names nothing: the run target
            # carries that row's own values, so it is not part of this.
            inherited_model = scope_model_override or (vibe_agent.model if vibe_agent else None)
            inherited_reasoning_effort = scope_reasoning_override or (
                vibe_agent.reasoning_effort if vibe_agent else None
            )
            effective_model, effective_reasoning_effort, explicit_overrides = session_model_settings(
                session_target if isinstance(session_target, dict) else None,
                fallback_model=resolved_target.get("model") or inherited_model,
                fallback_reasoning_effort=resolved_target.get("reasoning_effort") or inherited_reasoning_effort,
            )
            succession = await self._succeed_retired_session_route(
                context,
                session_target if isinstance(session_target, dict) else resolved_target,
                backend=agent_name,
                vibe_agent=vibe_agent,
            )
            if succession is not None:
                if succession.model and effective_model == succession.model[0]:
                    effective_model = succession.model[1]
                if succession.reasoning_effort and effective_reasoning_effort == succession.reasoning_effort[0]:
                    effective_reasoning_effort = succession.reasoning_effort[1]
            materialized_agent_identity = bool(
                vibe_agent
                and isinstance(session_target, dict)
                and not session_target.get("agent_id")
                and not session_target.get("agent_name")
            )
            # Materialize the resolved route into EMPTY Workbench session
            # columns at turn start. A session created on an inherited default
            # carries NULLs (dispatch resolves the live Agent default); without
            # pinning, the chat header shows an Agent with no model / effort
            # after the first message. Scheduled IM turns can carry the same
            # target projection, so the platform gate is essential: their model
            # semantics remain owned by channel routing.
            if (
                context.platform == "avibe"
                and not platform_payload.get("native_restart")
                and isinstance(session_target, dict)
                and session_target.get("id")
                and (
                    materialized_agent_identity
                    or (effective_model and not session_target.get("model"))
                    or (effective_reasoning_effort and not session_target.get("reasoning_effort"))
                )
            ):
                materialize = getattr(self.sessions, "materialize_agent_session_route", None)
                if callable(materialize):
                    try:
                        if not session_target.get("reasoning_effort"):
                            effective_reasoning_effort = await self._inherited_effort_for_model(
                                agent_name, effective_model, effective_reasoning_effort, own_model=inherited_model,
                            )
                            inherited_reasoning_effort = effective_reasoning_effort
                        materialize(
                            str(session_target["id"]),
                            agent_id=vibe_agent.id if materialized_agent_identity else None,
                            agent_name=vibe_agent.name if materialized_agent_identity else None,
                            model=effective_model,
                            reasoning_effort=effective_reasoning_effort,
                            expected_route={
                                "agent_id": session_target.get("agent_id"),
                                "agent_name": session_target.get("agent_name"),
                                "agent_backend": session_target.get("agent_backend"),
                                "agent_variant": session_target.get("agent_variant"),
                                "model": session_target.get("model"),
                                "reasoning_effort": session_target.get("reasoning_effort"),
                                "explicit_overrides": sorted(explicit_overrides),
                            },
                        )
                    except Exception:
                        logger.debug("Session route materialization failed; dispatch continues", exc_info=True)

            matched_prefix = None
            subagent_message = None
            subagent_name = None
            subagent_model = None
            subagent_reasoning_effort = None
            delivery_context = platform_payload.get("delivery_admission_context")
            restored_route = (
                delivery_context.get("message_handler_route")
                if durable_delivery_owned and isinstance(delivery_context, dict)
                else None
            )
            restored_route = restored_route if isinstance(restored_route, dict) else None

            if durable_delivery_owned:
                self._restore_reaction_target(context, delivery_context)

            resume = platform_payload.get("native_restart")
            if restored_route is not None:
                base_session_id = str(
                    restored_route.get("base_session_id") or base_session_id
                )
                composite_key = str(
                    restored_route.get("composite_session_id") or composite_key
                )
                subagent_name = restored_route.get("subagent_name") or None
                matched_prefix = restored_route.get("subagent_key") or None
                subagent_model = restored_route.get("subagent_model") or None
                subagent_reasoning_effort = (
                    restored_route.get("subagent_reasoning_effort") or None
                )
                if restored_route.get("routing_subagent"):
                    spec = dict(context.platform_specific or {})
                    spec["routing_subagent"] = subagent_name
                    context.platform_specific = spec
            elif not resume and agent_name in NATIVE_CLI_BACKENDS:
                from modules.agents.subagent_router import (
                    load_antigravity_subagent,
                    load_claude_subagent,
                    load_codex_subagent,
                    normalize_subagent_name,
                    parse_subagent_prefix,
                )

                parsed = parse_subagent_prefix(control_message)
                if parsed:
                    normalized = normalize_subagent_name(parsed.name)
                    if agent_name == "opencode":
                        try:
                            opencode_agent = self.controller.agent_service.agents.get("opencode")
                            if opencode_agent and hasattr(opencode_agent, "current_server"):
                                async with opencode_agent.current_server() as server:
                                    opencode_agents = await server.get_available_agents(
                                        self.controller.get_cwd(context)
                                    )
                                name_map = {
                                    normalize_subagent_name(a.get("name", "")): a
                                    for a in opencode_agents
                                    if a.get("name")
                                }
                                match = name_map.get(normalized)
                                if match:
                                    subagent_name = match.get("name")
                                    subagent_model = server.get_explicit_subagent_model(subagent_name)
                        except Exception as err:
                            logger.warning(f"Failed to resolve OpenCode subagent: {err}")
                    elif agent_name == "claude":
                        try:
                            from pathlib import Path

                            subagent_def = await read_folder(working_path, lambda: load_claude_subagent(
                                normalized, project_root=Path(working_path),
                            ))
                            if subagent_def:
                                subagent_name = subagent_def.name
                                subagent_model = subagent_def.model
                                subagent_reasoning_effort = subagent_def.reasoning_effort
                        except Exception as err:
                            logger.warning(f"Failed to resolve Claude subagent: {err}")
                    elif agent_name == "codex":
                        try:
                            from pathlib import Path

                            subagent_def = await read_folder(working_path, lambda: load_codex_subagent(
                                normalized, project_root=Path(working_path),
                            ))
                            if subagent_def:
                                subagent_name = subagent_def.name
                                subagent_model = subagent_def.model
                                subagent_reasoning_effort = subagent_def.reasoning_effort
                        except Exception as err:
                            logger.warning(f"Failed to resolve Codex subagent: {err}")
                    elif agent_name == "antigravity":
                        try:
                            from pathlib import Path

                            subagent_def = await read_folder(working_path, lambda: load_antigravity_subagent(
                                normalized, project_root=Path(working_path),
                            ))
                            if subagent_def:
                                subagent_name = subagent_def.name
                                subagent_model = subagent_def.model
                                subagent_reasoning_effort = subagent_def.reasoning_effort
                        except Exception as err:
                            logger.warning(f"Failed to resolve Antigravity subagent: {err}")

                    if subagent_name:
                        matched_prefix = parsed.name
                        subagent_message = parsed.message

            namespaced_subagent_backend = _uses_namespaced_subagent_session(agent_name)
            if restored_route is None and not resume:
                if subagent_name and subagent_message:
                    message = subagent_message
                    if namespaced_subagent_backend:
                        base_session_id = f"{base_session_id}:{subagent_name}"
                        composite_key = f"{base_session_id}:{working_path}"
                elif namespaced_subagent_backend and routing_agent and not subagent_name:
                    # Update session IDs for routing-based agent to match SessionHandler
                    base_session_id = f"{base_session_id}:{routing_agent}"
                    composite_key = f"{base_session_id}:{working_path}"
                    subagent_name = routing_agent
                    if agent_name == "antigravity":
                        try:
                            from pathlib import Path

                            subagent_def = await read_folder(working_path, lambda: load_antigravity_subagent(
                                normalize_subagent_name(routing_agent), project_root=Path(working_path),
                            ))
                            if subagent_def:
                                subagent_model = subagent_def.model
                                subagent_reasoning_effort = subagent_def.reasoning_effort
                        except Exception as err:
                            logger.warning(f"Failed to resolve Antigravity routing subagent: {err}")
                    # Flag the routing-default subagent so the backends' reserved-native
                    # resume shortcut treats it like an explicit subagent: this namespaced
                    # base has its OWN thread, so resuming the MAIN session's reserved
                    # native here would wrongly replay the main transcript under the
                    # subagent on the first turn after the subagent is enabled (Codex P2).
                    spec = dict(context.platform_specific or {})
                    spec["routing_subagent"] = routing_agent
                    context.platform_specific = spec

            # The subagent an explicit prefix named; the admission policy decides
            # what it means for this input's priority.
            explicit_subagent = (
                subagent_name
                if restored_route is None and subagent_message is not None
                else None
            )

            if namespaced_subagent_backend and subagent_name:
                spec = dict(context.platform_specific or {})
                spec["backend_base_session_id"] = base_session_id
                spec["backend_composite_session_id"] = composite_key
                context.platform_specific = spec

            # Resolve remote attachments before admission so a queued Delivery
            # owns stable local media references and can survive a restart.
            processed_files = None
            attachment_errors: List[str] = []
            downloaded_attachment_paths: list[str] = []
            if context.files:
                existing_local_paths = {
                    str(attachment.local_path)
                    for attachment in context.files
                    if isinstance(attachment, FileAttachment)
                    and attachment.local_path
                }
                attachment_batch = await self._materialize_file_attachments(context)
                attachment_lease = attachment_batch.lease
                processed_files = list(attachment_batch.attachments) or None
                attachment_errors = list(attachment_batch.display_errors)
                if processed_files:
                    downloaded_attachment_paths = [
                        str(attachment.local_path)
                        for attachment in processed_files
                        if isinstance(attachment, FileAttachment)
                        and attachment.local_path
                        and str(attachment.local_path) not in existing_local_paths
                    ]
                    logger.info(
                        "Processed %s file attachments for message",
                        len(processed_files),
                    )

            if durable_ingress_enabled and not durable_delivery_owned:
                admitted = await self._admit_human_delivery(
                    manager=delivery_manager,
                    context=context,
                    dispatch_text=self._append_attachment_errors(
                        message,
                        attachment_errors,
                    ),
                    display_text=control_message,
                    processed_files=processed_files or [],
                    session_key=session_key,
                    agent_name=agent_name,
                    session_anchor=base_session_id,
                    working_path=working_path,
                    vibe_agent=vibe_agent,
                    explicit_subagent=explicit_subagent,
                    downloaded_attachment_paths=downloaded_attachment_paths,
                    attachment_lease=attachment_lease,
                    admission_context={
                        # The reaction target is not always the sender's own
                        # message (a quick reply reacts on its bot echo), and it
                        # cannot be rebuilt from the Delivery snapshot.
                        "processing_indicator_message_id": self._reaction_target(
                            context
                        ),
                        "message_handler_route": {
                            "base_session_id": base_session_id,
                            "composite_session_id": composite_key,
                            "subagent_name": subagent_name,
                            "subagent_key": matched_prefix,
                            "subagent_model": subagent_model,
                            "subagent_reasoning_effort": subagent_reasoning_effort,
                            "routing_subagent": bool(
                                (context.platform_specific or {}).get(
                                    "routing_subagent"
                                )
                            ),
                        }
                    },
                )
                if admitted:
                    attachment_lease = None
                    return None

            if attachment_lease is not None:
                attachment_lease.adopt()
                await finish_attachment_cleanup(attachment_lease.release)
                attachment_lease = None

            if is_human:
                # The concise status bubble (footer-only at turn start) is now
                # posted by AgentService.handle_message after the runtime gate is acquired,
                # so it only appears once this turn truly starts (not while it is
                # queued). See _begin_turn_status there.
                # The line that nobody has seen its words is nothing he wrote: no sign that it was received.
                processing_indicator = await self.controller.processing_indicator.start(
                    context, agent_name, enabled=(context.platform_specific or {}).get("author_name") != NET)

            if is_human and subagent_name and context.message_id:
                try:
                    reaction = SUBAGENT_REACTION_EMOJI
                    await self._get_im_client(context).add_reaction(
                        context,
                        context.message_id,
                        reaction,
                    )
                except Exception as err:
                    logger.debug(f"Failed to add subagent reaction: {err}")
                # Keep 👀 alive; the agent will remove it on result/error
                # via the normal ack_reaction lifecycle. Previously 👀 was
                # removed here immediately, leaving no processing indicator
                # for the entire duration of the subagent run.

            # A background task's prompt is only visible in the Workbench transcript
            # (the ``harness`` Message row); stage it so the IM conversation gets the
            # question the following reply answers. Staged here because this point is
            # past every ``suppress_delivery`` resolution (the ``agent_run_target`` and
            # thread-anchor branches settle it only after ``get_session_info``) and
            # covers the durable Delivery path too, which skips the mirror branch
            # above; the send itself happens at the real turn start, once the runtime
            # gate is held (see ``_stage_harness_prompt_echo``).
            # ``control_message`` rather than ``message``: subagent routing above
            # strips a matched ``name:`` prefix off ``message``, and the echo must show
            # the prompt as it was stored (which is what the Workbench row shows too),
            # including the prefix that names the requested subagent.
            if source != self.TURN_SOURCE_HUMAN and not resume:
                self._stage_harness_prompt_echo(context, control_message)

            if resume:
                if (not vibe_agent or vibe_agent.id != resume["agent_id"] or agent_name != resume["backend"]
                        or subagent_name or working_path != resume["cwd"]):
                    raise RuntimeError("original native Turn route unavailable")
                effective_model = inherited_model = resume.get("selection") or resume["model"]
                effective_reasoning_effort = inherited_reasoning_effort = resume.get("reasoning_effort")
                explicit_overrides = {"model", "reasoning_effort"}
                input_metadata = None
                user_message = message
            else:
                user_message = self._get_user_message(context, message)
                # Bot IM audio was transcribed before admission, inside the sender's quote.
                audio_transcripts = [] if payload.get("im_origin") else await self._transcribe_audio_attachments(
                    context, processed_files or []
                )
                if audio_transcripts:
                    message = append_audio_transcripts_to_message(message, audio_transcripts)
                    user_message = append_audio_transcripts_to_message(user_message, audio_transcripts)
                    await self._echo_audio_transcripts_if_enabled(context, audio_transcripts)

                message = self._append_attachment_errors(message, attachment_errors)
                input_metadata = await self.prepare_input_metadata(context, human=is_human)

            if vibe_agent:
                spec = dict(context.platform_specific or {})
                spec["resolved_vibe_agent"] = {
                    "id": vibe_agent.id,
                    "name": vibe_agent.name,
                    "backend": vibe_agent.backend,
                }
                context.platform_specific = spec

            system_prompt = vibe_agent.system_prompt if vibe_agent else None
            spec = context.platform_specific or {}
            recorded = spec.get("vibey_execution") if spec.get("vibey_resume") is True else None
            if isinstance(recorded, dict):
                # A Turn rerun after a restart runs with the request it was accepted with, as
                # its native start recorded it, not the Agent settings edited since: those
                # reach the next Turn. Here, before the shared model validation.
                effective_model = recorded.get("model")
                effective_reasoning_effort = recorded.get("reasoning_effort")
                # Except a model or effort the list dropped, which its Session just moved off.
                if succession is not None and succession.model and effective_model == succession.model[0]:
                    effective_model = succession.model[1]
                if (
                    succession is not None
                    and succession.reasoning_effort
                    and effective_reasoning_effort == succession.reasoning_effort[0]
                ):
                    effective_reasoning_effort = succession.reasoning_effort[1]
                system_prompt = recorded.get("system_prompt")
                # A setting the Session's row does not name stays what the Turn was accepted with.
                inherited_model, inherited_reasoning_effort = effective_model, effective_reasoning_effort
            request = self._build_agent_request(
                context=context,
                message=message,
                user_message=user_message,
                input_metadata=input_metadata,
                working_path=working_path,
                base_session_id=base_session_id,
                composite_session_id=composite_key,
                session_key=session_key,
                subagent_name=subagent_name,
                subagent_key=matched_prefix,
                subagent_model=subagent_model,
                subagent_reasoning_effort=subagent_reasoning_effort,
                vibe_agent_id=vibe_agent.id if vibe_agent else None,
                vibe_agent_name=vibe_agent.name if vibe_agent else None,
                vibe_agent_backend=vibe_agent.backend if vibe_agent else None,
                vibe_agent_model=effective_model,
                vibe_agent_reasoning_effort=effective_reasoning_effort,
                vibe_agent_model_explicit="model" in explicit_overrides,
                vibe_agent_reasoning_effort_explicit="reasoning_effort" in explicit_overrides,
                vibe_agent_inherited_model=inherited_model,
                vibe_agent_inherited_reasoning_effort=inherited_reasoning_effort,
                vibe_agent_system_prompt=system_prompt,
                processing_indicator=processing_indicator,
                files=processed_files,
            )
            request.failure_handler = lambda error: self._emit_agent_dispatch_failure(
                context,
                request,
                error,
            )
            if processing_indicator is not None:
                self.controller.processing_indicator.apply_to_request(request, processing_indicator)
            if not resume:
                await self._attach_backend_handoff(context, agent_name, request)
                await self._attach_unread_count(context, request)
            try:
                await self.controller.agent_service.handle_message(agent_name, request)
                agent_dispatched = True
                # Back-fill the human prompt's session_id now that dispatch has bound
                # the turn's session. IM inbound is mirrored scope-keyed BEFORE the
                # session PK exists (mirror_inbound runs above, pre-dispatch); the PK
                # now lives on platform_specific['agent_session_id'] — the same field
                # the agent reply uses — so a session's transcript stays complete.
                if (
                    is_human
                    and not durable_delivery_owned
                    and context.platform
                    and context.platform != "avibe"
                    and context.message_id
                ):
                    bound_session_id = (context.platform_specific or {}).get("agent_session_id")
                    if bound_session_id:
                        from core.message_mirror import link_inbound_message_session_async, scope_id_for_context

                        await link_inbound_message_session_async(
                            platform=context.platform,
                            native_message_id=context.message_id,
                            session_id=str(bound_session_id),
                            scope_id=scope_id_for_context(context),
                        )
            except KeyError:
                if request.failure_handled:
                    raise
                await self._handle_missing_agent(
                    context,
                    agent_name,
                    request=request,
                )
                # Clean up reaction on error
                await self._remove_ack_reaction(context, request)
                return f"agent '{agent_name}' is not available"
            finally:
                if request.ack_message_id:
                    await self._delete_ack(context.channel_id, request)
            return None
        except BotRoute:
            logger.info("Skipping Agent dispatch for Bot-bound IM scope on %s", resolve_context_platform(context))
            return None if is_human else BotRoute.agent_required
        except Exception as e:
            # Only a transport with a pending receipt can replay this input.
            # Do not announce failure while that transport still has a retry.
            retryable = False
            if context.on_inbound_result is not None:
                from core.vibe_agents import AgentUnavailableError
                from modules.agents.model_hub import ModelSupplyRefusal
                from storage.session_archive import ArchiveUnavailable

                retryable = not isinstance(
                    e, (AgentUnavailableError, ModelSupplyRefusal, _EmptyDelivery, ArchiveUnavailable)
                )
            logger.error(f"Error processing user message: {e}", exc_info=True)
            # Clean up reaction on any exception
            try:
                # Use the request once it exists; otherwise finish any indicator
                # selected during pre-dispatch context preparation.
                if request is not None:
                    await self._remove_ack_reaction(context, request)
                elif processing_indicator is not None:
                    await self.controller.processing_indicator.finish(
                        processing_indicator
                    )
            except Exception as cleanup_err:
                logger.debug(f"Failed to clean up reaction on error: {cleanup_err}")
            if not (retryable and context.inbound_retry_available) and not getattr(request, "failure_handled", False):
                await self._emit_agent_dispatch_failure(context, request, e)
            if retryable:
                context.resolve_inbound(received=False)
            return str(e)
        except BaseException:
            # Cancellation is not an Exception. Whoever starts the indicator
            # finishes it unless it was handed off to the tracked turn, which then
            # owns the cleanup (and the ⏹️/⚠️ receipt finishing here would pre-empt).
            if processing_indicator is not None and not processing_indicator.handed_off:
                try:
                    await self.controller.processing_indicator.finish(
                        request if request is not None else processing_indicator
                    )
                except Exception:
                    logger.debug("Failed to finish processing indicator on cancel", exc_info=True)
            raise
        finally:
            if attachment_lease is not None:
                await finish_attachment_cleanup(attachment_lease.release)
            if not agent_dispatched:
                # Synchronous completion — no async agent reply is coming, so
                # release any live streaming SSE waiter for this turn now
                # instead of holding it open until the dispatch safety
                # timeout. No-op for non-streaming (IM/CLI) turns.
                mark_complete = getattr(self.controller, "mark_turn_complete", None)
                if callable(mark_complete):
                    mark_complete(context)

    async def _emit_agent_dispatch_failure(
        self,
        context: MessageContext,
        request: AgentRequest | None,
        error: BaseException,
    ) -> None:
        """Report one backend dispatch failure through the shared live boundary.

        Like every backend failure notice, the text carries no markup: the Workbench draws
        notices as plain text. An IM sends it as its own markup, so the raw error is escaped
        by the formatter of the platform the notice goes to, never the primary one's.
        A Model Hub supply refusal is already the user's copy and names its own cause.
        """

        from core.vibe_agents import AgentUnavailableError
        from modules.agents.model_hub import ModelSupplyRefusal
        from storage.session_archive import ArchiveUnavailable

        if isinstance(error, AgentUnavailableError) and error.reason in {"disabled", "missing"}:
            agent = error.agent_name
            if error.reason == "missing":
                # A deleted Agent resolved by id names only that id; the session's
                # projection still carries the name the user knows.
                from core.agent_session_context import resolve_context_agent_session_target

                target = resolve_context_agent_session_target(context) or {}
                agent = str(target.get("agent_name") or "").strip() or agent
            label = display_name_for_backend(agent) if is_agent_backend(agent) else agent
            configured = await self._configured_failure_reason(context, agent)
            await self._emit_agent_cannot_run(
                context,
                request,
                configured or self._t(f"error.agentUnavailable.{error.reason}", agent=label),
                failing_backend=None,
                cause=error,
            )
            return
        if isinstance(error, ArchiveUnavailable):
            from vibe.archive_copy import archive_unavailable_human_message

            error_text = archive_unavailable_human_message(
                self._get_lang(),
                affected_session_ids=error.affected_session_ids,
                session_id=error.session_id,
            )
        elif isinstance(error, ModelSupplyRefusal):
            error_text = f"❌ {error}"
        else:
            detail = str(error)
            target = routed_delivery_context(context)
            if resolve_context_platform(target) != "avibe":
                detail = self._get_formatter(target).escape_special_chars(detail)
            error_text = f"❌ {self._t('error.processMessageFailed', error=detail)}"
        await emit_backend_failure(
            self.controller,
            context,
            str(getattr(request, "vibe_agent_backend", None) or "agent"),
            error_text,
            display_text=error_text,
            request=request,
            cause=error,
        )

    async def _emit_agent_cannot_run(
        self,
        context: MessageContext,
        request: AgentRequest | None,
        reason: str,
        *,
        failing_backend: Optional[str],
        cause: BaseException | None = None,
        escape_reason: bool = True,
    ) -> None:
        """Notify that the session's Agent cannot run, and offer to continue on Vibey.

        The Workbench draws the offer as a button from ``failure_next_step``: it moves
        the session to the built-in Vibey Agent and runs the failed input there. A
        chat app cannot change the session's Agent, so its notice says where to.
        Nothing is offered when Vibey is what cannot run, or is not available.
        Retrying on its own would fail the same way, so an input that never reached
        the backend waits for its owner in the Workbench: continue on Vibey, or Retry
        once it is back. A chat app has no Retry, so once its notice (which says to
        send the message again) is delivered, its input is retired instead of holding
        every later message behind it. A Harness run's input is its Run's to settle,
        and resending a generated prompt by hand would run it outside its Run, so a
        chat app is told only that the Agent cannot run.
        """
        target = routed_delivery_context(context)
        workbench = resolve_context_platform(target) == "avibe"
        # A background session's notice stays in its local history: it is read in the
        # Workbench, where the input waits like a Workbench one.
        background = bool((context.platform_specific or {}).get("suppress_delivery"))
        chat_input = not workbench and not background and not harness_run_identity(context, request)
        if not workbench and escape_reason:
            reason = self._get_formatter(target).escape_special_chars(reason)
        # Catalog and Model Hub reads: off the controller loop.
        offer = failing_backend != "vibey" and await asyncio.to_thread(self._builtin_vibey_available)
        if workbench or background:
            # The held input's hint names the notice's button only when there is one;
            # otherwise the notice offers Retry, which the general hint already names.
            mark_prewrite_recovery_required(context, "agent_unavailable" if offer else "agent_unavailable_no_alternative")
        output = output_with_next_step(request, CONTINUE_ON_VIBEY_NEXT_STEP) if offer and workbench else None
        text = f"❌ {reason}"
        if offer and workbench:
            text = f"{text}\n{self._t('error.continueOnVibey.workbench')}"
        elif chat_input:
            # Its input is retired below, so it will not run once the Agent is back.
            next_step = "error.continueOnVibey.im" if offer else "error.agentUnavailable.resendLater"
            text = f"{text}\n{self._t(next_step)}"
        delivery = DeliveryEvidence() if chat_input else None
        try:
            await emit_backend_failure(
                self.controller,
                context,
                str(failing_backend or getattr(request, "vibe_agent_backend", None) or "agent"),
                text,
                display_text=text,
                request=request,
                output=output,
                delivery=delivery,
                cause=cause,
            )
        finally:
            # A chat app's input is retired only once the user was told to send it
            # again, even if settling the turn then raised; an undelivered notice
            # leaves it to the ordinary startup retries.
            if delivery is not None and delivery.delivered:
                mark_prewrite_input_retired(context, "agent_unavailable")

    def _builtin_vibey_available(self) -> bool:
        """Whether a continuation on Vibey could run now: its built-in Agent exists and
        the Model Hub supplies it a model (the same check the continuation click makes).
        Blocking. A problem with Vibey's own selected model is not predicted here: the
        continuation then ends with Vibey's own notice, which says what to fix."""
        from config.v2_config import hub_supply_block

        store = getattr(self.controller, "vibe_agent_store", None)
        getter = getattr(store, "get_builtin_default_agent_for_backend", None)
        if not callable(getter):
            return False
        try:
            hub_store = getattr(getattr(self.controller, "model_hub_service", None), "store", None)
            hub = hub_store.load() if hub_store is not None else None
            return getter("vibey") is not None and hub_supply_block("vibey", hub) is None
        except Exception:
            logger.debug("Could not resolve whether Vibey can run", exc_info=True)
            return False

    async def _input_names(self, context: MessageContext) -> tuple[str, str | None]:
        sender = await self._input_user_name(context)
        platform = resolve_context_platform(context)
        clients = getattr(self.controller, "im_clients", None)
        # Don't let the primary transport answer a different platform's lookup.
        client = clients.get(platform) if isinstance(clients, dict) else self._get_im_client(context)
        return sender, await self._channel_names.lookup(client, context)

    async def _send_removed_bot_notice(self, context: MessageContext, name: str) -> None:
        from dataclasses import replace

        platform = resolve_context_platform(context)
        lookup_platform = "lark" if platform == "feishu" else platform
        clients = getattr(self.controller, "im_clients", None)
        client = clients.get(lookup_platform) if isinstance(clients, dict) else self._get_im_client(context)
        if client is None:
            logger.warning("Skipping removed-Bot notice: no IM client for %s", lookup_platform or "unknown")
            return
        target = replace(context, thread_id=None) if lookup_platform == "telegram" and context.thread_id == "1" else context
        try:
            formatter = getattr(client, "formatter", self.formatter)
            escape = getattr(formatter, "escape_special_chars", None)
            escaped_name = escape(name) if callable(escape) else name
            text = self._t("message.removedBotNotice", name=escaped_name)
            await client.send_message(target, text, parse_mode="markdown")
        except Exception:
            logger.warning("Failed to send removed-Bot notice to %s", lookup_platform or "unknown", exc_info=True)

    async def _deliver_bot_input(self, context: MessageContext, handle: str, message: str) -> None:
        from core.runtime_work import land_step
        from .im_delivery import RemovedBotNotice, deliver_bot_input, prepare_im_files, reserve_bot_input

        manager = self.controller.session_turns
        sender, channel = await self._input_names(context)
        batch = await self._materialize_file_attachments(context) if context.files else None
        lease = batch.lease if batch else None
        try:
            files = list(batch.attachments) if batch else []
            if batch:
                message = self._append_attachment_errors(message, list(batch.display_errors))
                transcripts = await self._transcribe_audio_attachments(context, files)
                message = append_audio_transcripts_to_message(message, transcripts)
            prepared = await prepare_im_files(files, lease, for_bot=True)
            # Don't release downloaded files while the writer can still commit their tokens.
            step, cancelled = await land_step(asyncio.to_thread(
                reserve_bot_input, context, handle, message, sender, prepared, channel_name=channel,
            ))
            row = step.result()
            if isinstance(row, dict) and lease:
                lease.adopt()
            if cancelled:
                raise asyncio.CancelledError
            if not row:
                return
        finally:
            if lease:
                await finish_attachment_cleanup(lease.release)
        if isinstance(row, RemovedBotNotice):
            await self._send_removed_bot_notice(context, row.name)
            return
        # The transaction, not the subsequent Turn, owns this input now.
        context.resolve_inbound(received=True)
        result = await deliver_bot_input(manager, row, has_attachments=bool(files))
        await self._report_im_admission(context, result, row["session_id"])

    async def _admit_human_delivery(
        self,
        *,
        manager: Any,
        context: MessageContext,
        dispatch_text: str,
        display_text: str,
        processed_files: List[FileAttachment],
        session_key: str,
        agent_name: str,
        session_anchor: str,
        working_path: str,
        vibe_agent: Any,
        explicit_subagent: Optional[str],
        downloaded_attachment_paths: List[str],
        admission_context: dict[str, Any],
        attachment_lease: Any = None,
    ) -> bool:
        """Transfer one IM input to its durable owner before native work."""

        session_id = self.session_handler.ensure_agent_session_id(
            context,
            session_key=session_key,
            agent_name=agent_name,
            session_anchor=session_anchor,
            working_path=working_path,
            vibe_agent_id=getattr(vibe_agent, "id", None),
            vibe_agent_name=getattr(vibe_agent, "name", None),
        )
        if not session_id:
            raise RuntimeError("Could not reserve the Agent Session before delivery")

        from core.input_admission import (
            InputEnvelope,
            InputProvenance,
            InputSender,
            admit_input,
        )
        from core.runtime_work import land_step
        from core.session_turns import DeliveryRequest
        from storage import message_deliveries, message_quotes, messages_service
        from storage.agent_session_rows import reserve_write_lock
        from storage.db import get_cached_sqlite_engine
        from core.im_input import im_address, im_origin
        from .im_delivery import prepare_im_files, register_im_files

        # The display copy also sets the length used when replaying a merged steer.
        display_text = message_deliveries.human_text(display_text)
        dispatch_text = message_deliveries.human_text(dispatch_text)
        author_name, channel = await self._input_names(context)

        async def discard_unowned() -> None:
            if attachment_lease is not None:
                await finish_attachment_cleanup(attachment_lease.release)
            elif downloaded_attachment_paths:
                await finish_attachment_cleanup(lambda: self._cleanup_unowned_attachment_paths(downloaded_attachment_paths))

        def reserve(prepared, admission_context):
            duplicate_delivery_id = request = None
            with get_cached_sqlite_engine().begin() as conn:
                from core.message_mirror import _scope_id_for_session
                from storage.archive_writes import rehydrate

                reserve_write_lock(conn)
                rehydrate(conn, session_id, reserved=True)
                scope_id = _scope_id_for_session(conn, session_id)
                platform = str(context.platform or "")
                native_message_id = str(context.message_id or "").strip()
                if native_message_id and messages_service.native_message_exists(
                    conn,
                    platform=platform,
                    scope_id=scope_id,
                    native_message_id=native_message_id,
                ):
                    duplicate_delivery_id = ""
                elif native_message_id:
                    existing = message_deliveries.get_delivery_by_native_identity(
                        conn,
                        platform=platform,
                        native_message_id=native_message_id,
                        scope_id=scope_id,
                        session_id=session_id,
                        normalize_legacy=True,
                    )
                    if existing is not None:
                        duplicate_delivery_id = str(existing["id"])

                if duplicate_delivery_id is None:
                    attachment_refs = register_im_files(conn, session_id, scope_id, prepared)

                    if not message_deliveries.has_substantive_input(
                        dispatch_text,
                        has_attachments=bool(attachment_refs),
                    ):
                        raise _EmptyDelivery("Message contains no deliverable text or attachment")

                    # Host-only admission context, not client metadata or Harness authority.
                    # Quick-reply echoes and legacy inputs can lack a native message ID.
                    if platform in IM_PLATFORMS and native_message_id:
                        origin = im_origin(
                            conn, context, im_address(context), sender_name=author_name,
                            channel_name=channel, text=display_text,
                        )
                        if origin:
                            admission_context = {**admission_context, "im_origin": origin}
                    content = {"text": display_text}
                    if attachment_refs:
                        content["attachments"] = attachment_refs
                    button_of = (context.platform_specific or {}).get("button_of")
                    if button_of and (quoted := message_quotes.pressed_in_app(conn, session_id, platform, button_of)):
                        content[message_quotes.KEY] = quoted
                    envelope = InputEnvelope(
                        session_id=session_id,
                        scope_id=scope_id,
                        sender=InputSender(
                            "user",
                            str(context.user_id or "").strip() or None,
                            author_name,
                        ),
                        kind="user",
                        provenance=InputProvenance(
                            source="im",
                            platform=platform,
                            native_message_id=native_message_id or None,
                            parent_native_message_id=(
                                str(context.thread_id or "").strip() or None
                            ),
                        ),
                        dispatch_text=dispatch_text,
                        text=display_text,
                        content=content,
                        message_kind=(
                            "original"
                            if context.is_original_human_text is True
                            or context.is_original_human_attachment is True
                            else context.message_kind
                        ),
                        backend=agent_name,
                        subagent=explicit_subagent,
                    )
                    delivery_id = message_deliveries.new_delivery_id()
                    admitted = admit_input(
                        conn,
                        envelope,
                        delivery_id=delivery_id,
                        dedupe_key=message_deliveries.native_dedupe_key(
                            platform,
                            envelope.provenance.native_message_id,
                            scope_id=scope_id,
                        ),
                        admission_context=admission_context,
                        reuse_existing=True,
                    )
                    if str(admitted.delivery["id"]) != delivery_id:
                        raise RuntimeError(
                            "native Delivery appeared after writer reservation"
                        )
                    if platform in IM_PLATFORMS and (context.platform_specific or {}).get("is_dm"):
                        from storage.settings_service import fill_dm_display_name

                        fill_dm_display_name(conn, im_address(context).platform, context.user_id, author_name)
                    request = DeliveryRequest(
                        session_id=session_id,
                        priority=admitted.decision.priority,
                        content=dispatch_text,
                        has_content=True,
                        delivery_id=delivery_id,
                        scope_id=scope_id,
                        platform=platform,
                        source=envelope.provenance.origin,
                        author=envelope.sender.kind,
                        message_type=envelope.kind,
                        author_id=envelope.sender.id,
                        author_name=envelope.sender.name,
                        display_text=display_text,
                        content_json=content,
                        admission_context=admission_context,
                        native_message_id=envelope.provenance.native_message_id,
                        parent_native_message_id=(
                            envelope.provenance.parent_native_message_id
                        ),
                        message_kind=envelope.message_kind,
                    )
            return duplicate_delivery_id, request

        try:
            prepared = await prepare_im_files(processed_files, attachment_lease)
            # A cancelled waiter cannot stop SQLite. Land the whole transaction
            # before deciding who owns the files, even during shutdown.
            step, cancelled = await land_step(asyncio.to_thread(reserve, prepared, admission_context))
            duplicate_delivery_id, request = step.result()
        except (Exception, asyncio.CancelledError):
            await discard_unowned()
            raise

        if duplicate_delivery_id is not None:
            await discard_unowned()
            if cancelled:
                raise asyncio.CancelledError
            if duplicate_delivery_id:
                payload = dict(context.platform_specific or {})
                payload["delivery_id"] = duplicate_delivery_id
                context.platform_specific = payload
            return True

        if request is None:
            raise RuntimeError("Delivery reservation did not produce a request")
        if attachment_lease is not None:
            attachment_lease.adopt()
        context.resolve_inbound(received=True)
        if attachment_lease is not None:
            await finish_attachment_cleanup(attachment_lease.release)
        if cancelled:
            raise asyncio.CancelledError
        result = await manager.deliver(request, context=context)
        await self._report_im_admission(context, result, session_id)
        return True

    async def _report_im_admission(self, context: MessageContext, result: Any, session_id: str) -> None:
        payload = dict(context.platform_specific or {})
        payload["delivery_id"] = result.delivery_id
        context.platform_specific = payload
        if result.state in {
            "queued",
            "pending_steer",
            "steering",
            "reconciling_steer",
        }:
            from core.inbox_events import bus

            bus.publish("queue.updated", {"session_id": session_id})
        # This is the only place that knows an input's admission outcome: a
        # Delivery that did not start its own turn returns here and the caller
        # stops, so without a receipt the user sees nothing at all for every
        # message sent while a turn is running.
        await self._ack_delivery_admission(context, result)

    @staticmethod
    def _reaction_target(context: MessageContext) -> Optional[str]:
        """The message this input's reactions belong on, when it is not its own.

        A quick-reply callback is dispatched with ``message_id=None`` (to bypass
        platform event dedup) and reacts on its bot echo instead. The echo id
        only exists in this process, so it has to travel with the Delivery.
        """

        target = (context.platform_specific or {}).get(
            "processing_indicator_message_id"
        )
        return str(target) if target else None

    @staticmethod
    def _restore_reaction_target(
        context: MessageContext,
        delivery_context: Any,
    ) -> None:
        """Put a Delivery's reaction target back on its rehydrated context.

        Durable hydration restores only the native message id, so without this a
        promoted quick-reply Delivery computes a different receipt key: its 👌
        would never be cleared and its own indicator would target the synthetic
        delivery id instead of the echo.
        """

        if not isinstance(delivery_context, dict):
            return
        target = delivery_context.get("processing_indicator_message_id")
        if not target:
            return
        spec = dict(context.platform_specific or {})
        spec["processing_indicator_message_id"] = str(target)
        context.platform_specific = spec

    async def _ack_delivery_admission(self, context: MessageContext, result: Any) -> None:
        """Report one admission outcome back to the sender, best effort."""

        indicator = getattr(self.controller, "processing_indicator", None)
        ack = getattr(indicator, "ack_delivery_state", None)
        if not callable(ack):
            return
        try:
            await ack(
                context,
                state=str(getattr(result, "state", "") or ""),
                admission=str(getattr(result, "admission", "") or ""),
            )
        except Exception as err:
            logger.debug("Failed to acknowledge delivery admission: %s", err)

    @staticmethod
    def _cleanup_unowned_attachment_paths(paths: List[str]) -> None:
        from pathlib import Path

        for path in dict.fromkeys(str(value) for value in paths if value):
            try:
                Path(path).unlink(missing_ok=True)
            except Exception as err:
                logger.warning("Failed to remove unowned attachment %s: %s", path, err)

    def _is_duplicate_human_delivery(self, context: MessageContext) -> bool:
        """Reject a retried native event before pre-admission side effects."""

        from storage.session_archive import ArchiveUnavailable

        if self._native_human_event_processed(context):
            return True
        platform = str(context.platform or "").strip()
        native_message_id = str(context.message_id or "").strip()
        if not platform or not native_message_id:
            return False
        try:
            from storage import message_deliveries, messages_service
            from storage.db import get_cached_sqlite_engine
            from core.message_mirror import scope_id_for_context
            from core.im_input import bot_im_identity

            scope_id = scope_id_for_context(context)

            with get_cached_sqlite_engine().connect() as conn:
                if platform != "avibe":
                    _, native_id = bot_im_identity(context)
                    if native_id and message_deliveries.get_delivery_by_native_identity(
                        conn, platform='avibe', native_message_id=native_id, scope_id=None,
                    ):
                        return True
                if messages_service.native_message_exists(
                    conn,
                    platform=platform,
                    scope_id=scope_id,
                    native_message_id=native_message_id,
                ):
                    return True
                return bool(
                    message_deliveries.get_delivery_by_native_identity(
                        conn,
                        platform=platform,
                        native_message_id=native_message_id,
                        scope_id=scope_id,
                    )
                    is not None
                )
        except ArchiveUnavailable:
            raise
        except Exception:
            logger.exception(
                "Could not preflight native Message dedupe for %s:%s",
                platform,
                native_message_id,
            )
            return False

    def _native_human_event_processed(self, context: MessageContext) -> bool:
        message_ts = context.message_id
        thread_ts = context.thread_id or context.message_id
        if not message_ts or not thread_ts:
            return False
        legacy_keys = (str(context.channel_id), str(thread_ts), str(message_ts))
        dedup_keys = self._processed_message_dedup_keys(context, str(thread_ts), str(message_ts))
        checker = getattr(self.sessions, "has_processed_message", None)
        if callable(checker):
            if checker(*dedup_keys):
                return True
            return self._claimed_before_dedup_namespacing(dedup_keys, legacy_keys)
        checker = getattr(self.sessions, "is_message_already_processed", None)
        if not callable(checker):
            return False
        if checker(*dedup_keys):
            return True
        return self._claimed_before_dedup_namespacing(dedup_keys, legacy_keys)

    def _claim_native_human_event(self, context: MessageContext) -> bool:
        """Fence a native control input that intentionally creates no Delivery."""

        message_ts = context.message_id
        thread_ts = context.thread_id or context.message_id
        if not message_ts or not thread_ts:
            return True
        legacy_keys = (str(context.channel_id), str(thread_ts), str(message_ts))
        dedup_keys = self._processed_message_dedup_keys(context, str(thread_ts), str(message_ts))
        if self._claimed_before_dedup_namespacing(dedup_keys, legacy_keys):
            return False
        try_record = getattr(self.sessions, "try_record_processed_message", None)
        if callable(try_record):
            recorded = try_record(*dedup_keys)
        else:
            recorded = not self.sessions.is_message_already_processed(*dedup_keys)
            if recorded:
                self.sessions.record_processed_message(
                    *dedup_keys,
                )
        if not recorded:
            logger.info(
                "Skipping already processed message: channel=%s, thread=%s, message=%s",
                context.channel_id,
                thread_ts,
                message_ts,
            )
        return bool(recorded)

    @staticmethod
    def _build_agent_request(**kwargs: Any) -> AgentRequest:
        try:
            signature = inspect.signature(AgentRequest)
        except (TypeError, ValueError):
            return AgentRequest(**kwargs)
        accepted = {name for name in signature.parameters if name != "self"}
        return AgentRequest(**{key: value for key, value in kwargs.items() if key in accepted})

    async def _transcribe_audio_attachments(
        self,
        context: MessageContext,
        files: List[FileAttachment],
    ) -> List[AudioTranscript]:
        asr_service = getattr(self.controller, "audio_asr_service", None)
        if not files or asr_service is None:
            return []
        refresh_config = getattr(self.controller, "_refresh_config_from_disk", None)
        if callable(refresh_config):
            refresh_config()
        try:
            return await asr_service.transcribe_attachments(files)
        except Exception as err:
            logger.warning(
                "Audio ASR augmentation failed for channel=%s message=%s: %s",
                context.channel_id,
                context.message_id,
                err,
            )
            return []

    async def _echo_audio_transcripts_if_enabled(
        self,
        context: MessageContext,
        transcripts: List[AudioTranscript],
    ) -> None:
        if not transcripts:
            return
        audio_asr_config = getattr(self.config, "audio_asr", None)
        if not getattr(audio_asr_config, "echo_transcript", True):
            return
        echo = format_audio_transcript_echo(
            transcripts,
            single_label=self._t("audio.transcriptEchoSingle"),
            multiple_label=self._t("audio.transcriptEchoMultiple"),
        )
        if not echo:
            return
        try:
            await self._get_im_client(context).send_message(context, echo)
        except Exception as err:
            logger.debug("Failed to echo audio transcript: %s", err, exc_info=True)

    def _stage_harness_prompt_echo(self, context: MessageContext, message: str) -> None:
        """Stage the Harness prompt for the outward echo at turn start.

        Staged instead of sent here: ``AgentService.handle_message`` blocks on the
        runtime turn gate before this turn really starts, so posting now would
        announce a queued task's prompt while another turn is still working — and
        would leave that prompt behind if the queued turn is cancelled.
        ``AgentService._begin_turn_status`` emits it once the gate is held, right
        before the status bubble, so the channel still reads trigger -> work ->
        result. The dispatcher still owns every gate (platform,
        ``suppress_delivery``, trigger kind, the ``runtime.harness_prompt_echo``
        switch) and the delivery target.
        """
        if not (message or "").strip():
            return
        spec = dict(context.platform_specific or {})
        spec[HARNESS_PROMPT_ECHO_SPEC_KEY] = message
        context.platform_specific = spec

    async def _attach_unread_count(self, context: MessageContext, request: AgentRequest) -> None:
        # Only a new dispatch reaches this point. In particular a steer shares
        # prepare_input_metadata(), but must not carry another Turn header.
        spec = context.platform_specific or {}
        turn, attempt = spec.get('turn_token'), spec.get('delivery_start_attempt_id')
        if not turn or not attempt or spec.get('vibey_resume'):
            return
        if spec.get('backend_base_session_id') or spec.get('routing_subagent'):
            return
        from core.agent_session_context import resolve_context_agent_session_target
        from core.mail import strangers_at_start
        from storage.agent_mailbox import unread_senders

        try:
            target = resolve_context_agent_session_target(context) or {}
            sid = target.get('id') or spec.get('agent_session_id')
            if sid:
                engine = self.controller.session_turns._sqlite_engine()
                counts, others = await asyncio.to_thread(unread_senders, engine, sid, turn, attempt)
                strangers = await asyncio.to_thread(strangers_at_start, engine, sid, turn, attempt)
                if counts or strangers:
                    request.input_metadata = replace(request.input_metadata or AgentInputMetadata(), unread_senders=counts,
                                                     unread_others=others, unread_strangers=strangers)
        except Exception:
            logger.warning('Could not attach unread counts for Turn=%s', turn)

    async def _attach_backend_handoff(
        self, context: MessageContext, backend: str, request: AgentRequest
    ) -> None:
        """Prepare a turn of a Session that switched backend and has not continued yet.

        The switch cleared the row's native and left ``backend_handoff``
        (``docs/plans/2026-10-22-session-backend-switch.md``). The row is read by
        primary key, whichever projection selected it (a Workbench target or an
        IM/CLI run target), because a projection can predate the switch. A turn that
        continues the Session's own conversation on the switched-to backend then:

        - drops any runtime that backend still caches for the Session from an earlier
          phase, while the row has no native yet, and stops every projection from
          offering a native the row no longer holds;
        - carries the handoff in its input, and is tagged so its native-start receipt
          can spend the marker.

        A turn into a namespaced conversation (a subagent) or on another backend (a
        one-off Agent run) neither carries nor spends it. Any failure fails the turn
        before dispatch, so the next turn retries; the first accepted turn on the new
        native is always one that carried the handoff.
        """
        from core.agent_session_context import resolve_context_agent_session_target
        from core.session_handoff import load_pending_handoff, pending_handoff_for_row

        spec = context.platform_specific or {}
        if spec.get("vibey_resume") is True:
            return
        # The same marks the backends namespace a conversation by: a Claude/Codex
        # subagent base (set above) or a routing-default subagent.
        if spec.get("backend_base_session_id") or spec.get("routing_subagent"):
            return
        target = resolve_context_agent_session_target(context) or {}
        session_id = str(target.get("id") or spec.get("agent_session_id") or "").strip()
        if not session_id:
            return
        turn_id = spec.get("turn_token")
        if backend != "vibey" and turn_id:
            try:
                from storage.person_stop import native_context

                engine = getattr(getattr(self.controller, "session_turns", None), "_sqlite_engine", None)
                if callable(engine):
                    prefix = await asyncio.to_thread(native_context, engine(), session_id, turn_id, backend)
                    if prefix:
                        request.input_metadata = replace(request.input_metadata or AgentInputMetadata(), stop_fact=prefix)
            except Exception:
                # This optional prefix must never prevent the real request or its handoff.
                logger.warning("Could not attach Stop context for Turn=%s", turn_id)
        read_row = getattr(self.sessions, "get_agent_session_by_id", None)
        if not callable(read_row):
            return
        row = await asyncio.to_thread(read_row, session_id)
        handoff = pending_handoff_for_row(row, backend)
        if handoff is None:
            return
        pending = await asyncio.to_thread(load_pending_handoff, row, handoff, backend)
        spec = dict(context.platform_specific or {})
        for key in ("agent_session_target", "agent_run_target"):
            projection = spec.get(key)
            if isinstance(projection, dict) and projection.get("native_session_id") != pending.native_session_id:
                spec[key] = {**projection, "native_session_id": pending.native_session_id}
        context.platform_specific = spec
        if not pending.native_session_id:
            agent = getattr(getattr(self.controller, "agent_service", None), "agents", {}).get(backend)
            release = getattr(agent, "release_native_runtime", None)
            if callable(release):
                await release(request)
        request.input_metadata = replace(request.input_metadata or AgentInputMetadata(), handoff=pending.text)
        spec = dict(context.platform_specific or {})
        spec[BACKEND_HANDOFF_TURN_KEY] = pending.handoff_id
        context.platform_specific = spec

    async def prepare_input_metadata(
        self, context: MessageContext, *, human: bool
    ) -> AgentInputMetadata:
        """Resolve stable sender facts without rendering execution context."""
        if not human:
            # Every input no person typed names its sender, from its dispatch provenance.
            spec = context.platform_specific or {}
            return AgentInputMetadata(harness_source=harness_label(spec), harness_hints=harness_hints(spec), harness_members=harness_members(spec),
                                      harness_late_warning=spec.get('harness_late_warning') is True,
                                      speaks_by_send=spec.get('speaks_by_send') is True,
                                      plans=tuple(spec.get('plan_lines') or ()), place=spec.get('topic_place'),
                                      system_authored=spec.get('system_authored_input') is True)
        spec = context.platform_specific or {}
        metadata = spec.get("message_metadata")
        admission = spec.get("delivery_admission_context") or {}
        origin = admission.get("im_origin") if context.platform in IM_PLATFORMS else None
        surface = admission.get("surface_request") if context.platform == "avibe" else None
        surface = ((surface["kind"], surface["display_name"])
                   if isinstance(surface, dict) and isinstance(surface.get("kind"), str)
                   and isinstance(surface.get("display_name"), str) else None)
        return AgentInputMetadata(
            im_origin=origin,
            # The line for words that are lost is from nobody. A comment on a page names its kind here (``show_annotation``).
            user_id=None if spec.get("delivery_source") == "harness" and spec.get("author_name") == NET else context.user_id,
            user_name=await self._input_user_name(context),
            workbench_owner=is_workbench_owner(context.platform, context.user_id, metadata),
            voice=is_voice_input(metadata),
            surface=surface,
            original_hardware_input=spec.get("original_hardware_input") is True,
            replies=OwnerReply.batch(spec.get('owner_reply_facts')) if context.platform == 'avibe' else (),
            source=source_label(metadata, context.platform),
            room=spec.get("room_input"),
            plans=tuple(spec.get("plan_lines") or ()),
            ticked=tuple(spec.get("ticked_lines") or ()),
            quoted=spec.get("quoted_words"), quotes=spec.get("quotes"), place=spec.get("topic_place"),
            mentions=tuple(spec.get("input_mentions") or ()),
            speaks_by_send=spec.get("speaks_by_send") is True,
        )

    async def _input_user_name(self, context: MessageContext) -> str:
        payload = context.platform_specific or {}
        if payload.get("author_name") and payload.get("author_id") == context.user_id:
            return str(payload["author_name"])
        platform = resolve_context_platform(context)
        if payload.get("is_dm") and platform in IM_PLATFORMS:
            return await self._dm_sender_name(context, platform) or context.user_id
        try:
            user_info = await self._get_im_client(context).get_user_info(context.user_id)
            return self._resolve_user_display_name(user_info, context.user_id)
        except Exception as e:
            logger.debug(f"Failed to fetch user info for {context.user_id}: {e}")
            return context.user_id

    @staticmethod
    def _delivery_user_text(context: MessageContext) -> str | None:
        payload = context.platform_specific or {}
        content = payload.get("message_content")
        if payload.get("delivery_ids") and isinstance(content, dict):
            text = content.get("text")
            if isinstance(text, str):
                return text
        return None

    @staticmethod
    def _get_control_message(context: MessageContext, message: str) -> str:
        original = MessageHandler._delivery_user_text(context)
        if original is not None:
            return original
        payload = context.platform_specific or {}
        control_text = payload.get("control_text")
        if isinstance(control_text, str):
            return control_text
        return message

    @staticmethod
    def _get_user_message(context: MessageContext, message: str) -> str:
        original = MessageHandler._delivery_user_text(context)
        if original is not None:
            return original
        payload = context.platform_specific or {}
        normalized_user_text = payload.get("normalized_user_text")
        if isinstance(normalized_user_text, str):
            return normalized_user_text
        return message

    async def handle_callback_query(self, context: MessageContext, callback_data: str):
        """Route callback queries to appropriate handlers"""
        try:
            logger.info(f"handle_callback_query called with data: {callback_data} for user {context.user_id}")
            im_client = self._get_im_client(context)

            settings_handler = self.controller.settings_handler
            command_handlers = self.controller.command_handler

            # Route based on callback data
            # Note: admin permission for protected callbacks is enforced by
            # the centralized auth pipeline (core.auth.check_auth) in IM
            # entry points before reaching this handler.
            if callback_data.startswith("toggle_msg_"):
                # Toggle message type visibility
                msg_type = callback_data.replace("toggle_msg_", "")
                await settings_handler.handle_toggle_message_type(context, msg_type)
            elif callback_data.startswith("toggle_"):
                # Legacy toggle handler (if any)
                setting_type = callback_data.replace("toggle_", "")
                handler = getattr(settings_handler, "handle_toggle_setting", None)
                if handler:
                    await handler(context, setting_type)

            elif callback_data == "info_msg_types":
                logger.info(f"Handling info_msg_types callback for user {context.user_id}")
                await settings_handler.handle_info_message_types(context)

            elif callback_data == "info_how_it_works":
                await settings_handler.handle_info_how_it_works(context)

            elif callback_data == "cmd_cwd":
                await command_handlers.handle_cwd(context)

            elif callback_data == "cmd_change_cwd":
                await command_handlers.handle_change_cwd_modal(context)

            elif callback_data in {"cmd_new", "cmd_clear"}:
                await command_handlers.handle_new(context)

            elif callback_data == "cmd_resume":
                await command_handlers.handle_resume(context)

            elif callback_data.startswith("auth_setup:"):
                await self.controller.agent_auth_service.handle_setup_callback(context, callback_data)

            elif callback_data == "cmd_settings":
                await settings_handler.handle_settings(context)

            elif callback_data == "cmd_routing":
                await settings_handler.handle_routing(context)

            elif callback_data.startswith("vibe_update_now"):
                # Discord update button handler
                target_version = None
                if ":" in callback_data:
                    target_version = callback_data.split(":", 1)[1] or None
                if hasattr(self.controller, "update_checker"):
                    await self.controller.update_checker.handle_update_button_click(context, target_version)
                else:
                    await im_client.send_message(
                        context,
                        self.formatter.format_warning(self._t("error.updateUnavailable")),
                    )

            elif callback_data.startswith("info_") and callback_data != "info_msg_types":
                # Generic info handler
                info_type = callback_data.replace("info_", "")
                info_text = self.formatter.format_info_message(
                    title=self._t("info.genericTitle", topic=info_type),
                    emoji="ℹ️",
                    footer=self._t("info.genericFooter"),
                )
                await im_client.send_message(context, info_text)

            elif callback_data.startswith("resume_session:"):
                # Feishu resume button: resume_session:{agent}:{session_id}
                parts = callback_data.split(":", 2)
                agent = parts[1] if len(parts) > 1 else None
                session_id = parts[2] if len(parts) > 2 else None
                await self.controller.session_handler.handle_resume_session_submission(
                    user_id=context.user_id,
                    channel_id=context.channel_id,
                    thread_id=context.thread_id,
                    agent=agent,
                    session_id=session_id,
                    is_dm=(context.platform_specific or {}).get("is_dm", False),
                    platform=context.platform or (context.platform_specific or {}).get("platform"),
                )

            elif callback_data.startswith("opencode_question:"):
                logger.info("Ignoring legacy OpenCode question callback because the question tool is disabled")

            elif callback_data.startswith("claude_question:"):
                if not self.session_handler:
                    raise RuntimeError("Session handler not initialized")

                base_session_id, working_path, composite_key = self.session_handler.get_session_info(context)
                session_key = self._get_session_key(context)
                request = AgentRequest(
                    context=context,
                    message=callback_data,
                    user_message="",
                    working_path=working_path,
                    base_session_id=base_session_id,
                    composite_session_id=composite_key,
                    session_key=session_key,
                )
                await self.controller.agent_service.handle_message("claude", request)

            elif callback_data.startswith("quick_reply:"):
                if await self._skip_bot_room(context):
                    return
                # Quick-reply button: treat the button text as a new user message
                reply_text = callback_data[len("quick_reply:") :]
                if reply_text:
                    # Remove buttons from the original message card.
                    remove_target_message_id = context.message_id
                    platform_payload_raw = context.platform_specific or {}
                    platform_payload = platform_payload_raw if isinstance(platform_payload_raw, dict) else {}
                    can_remove_via_interaction = bool(platform_payload.get("interaction"))
                    if not remove_target_message_id:
                        event_payload = platform_payload.get("event")
                        event_payload = event_payload if isinstance(event_payload, dict) else {}
                        event_context = event_payload.get("context")
                        event_context = event_context if isinstance(event_context, dict) else {}
                        event_open_message_id = (
                            event_payload.get("open_message_id") if isinstance(event_payload, dict) else ""
                        )
                        remove_target_message_id = (
                            platform_payload.get("message_id")
                            or platform_payload.get("open_message_id")
                            or event_context.get("open_message_id")
                            or event_open_message_id
                            or ""
                        )
                    try:
                        if remove_target_message_id or can_remove_via_interaction:
                            await im_client.remove_inline_keyboard(context, remove_target_message_id or "")
                        else:
                            logger.debug("Skip quick-reply keyboard removal: message id unavailable")
                    except Exception as err:
                        logger.debug(f"Failed to remove quick-reply buttons: {err}")

                    # Echo the selected quick reply as a bot message.
                    quick_reply_echo_id = None
                    try:
                        quick_reply_echo = self._t("message.quickReplyNote", text=reply_text)
                        quick_reply_echo_id = await im_client.send_message(
                            self.controller.processing_indicator.target_context(context),
                            quick_reply_echo,
                        )
                    except Exception as err:
                        logger.debug(f"Failed to send quick-reply echo message: {err}")

                    # Dispatch as a normal user message with message_id=None to
                    # bypass platform event dedup.  The echo message remains
                    # available as the processing-indicator reaction target.
                    reply_payload = dict(context.platform_specific or {})
                    if quick_reply_echo_id:
                        reply_payload["processing_indicator_message_id"] = quick_reply_echo_id
                    reply_payload["button_of"] = str(remove_target_message_id or "")  # The message it stands on, which it quotes.
                    context_for_reply = MessageContext(
                        user_id=context.user_id,
                        channel_id=context.channel_id,
                        platform=context.platform or (context.platform_specific or {}).get("platform"),
                        thread_id=context.thread_id,
                        message_id=None,
                        platform_specific=reply_payload or None,
                    )
                    await self.handle_user_message(context_for_reply, reply_text)

            else:
                logger.warning(f"Unknown callback data: {callback_data}")
                await im_client.send_message(
                    context,
                    self.formatter.format_warning(self._t("error.unknownAction", action=callback_data)),
                )

        except Exception as e:
            logger.error(f"Error handling callback query: {e}", exc_info=True)
            await self._get_im_client(context).send_message(
                context,
                self.formatter.format_error(self._t("error.processActionFailed", error=str(e))),
            )

    async def _handle_inline_stop(self, context: MessageContext) -> bool:
        """Return whether the inline command was consumed, not whether a Turn stopped."""
        return await self._run_bounded_room_stop(context, self._handle_inline_stop_inner(context), timeout_result=True)

    async def _handle_inline_stop_inner(self, context: MessageContext) -> bool:
        try:
            if not self.session_handler:
                raise RuntimeError("Session handler not initialized")

            base_session_id = self.session_handler.get_base_session_id(context)
            session_key = self._get_session_key(context)
            manager = getattr(self.controller, "session_turns", None)
            cancel = getattr(manager, "cancel", None)
            session_id = str(
                (context.platform_specific or {}).get("agent_session_id") or ""
            ).strip()
            if not session_id and callable(cancel):
                engine_getter = getattr(manager, "_sqlite_engine", None)
                db_engine = (
                    engine_getter()
                    if callable(engine_getter)
                    else getattr(self.controller, "sqlite_engine", None)
                )
                if db_engine is not None:
                    from core.services.agent_run_target import find_existing_session_for_context

                    existing = await asyncio.to_thread(
                        find_existing_session_for_context,
                        context,
                        controller=self.controller,
                        base_session_id=base_session_id,
                        engine=db_engine,
                    )
                    session_id = str((existing or {}).get("id") or "").strip()
                    self._note_stop_backend(existing.get("agent_backend") if isinstance(existing, dict) else None)
            if self._room_stop_closed():
                return True
            if session_id and callable(cancel):
                result = await cancel(session_id, person_stop=True, wait_for_interrupt=True)
                handled = bool(isinstance(result, dict) and result.get("ok"))
                if handled:
                    if result.get("joined_existing_interrupt") is True:
                        logger.warning("Inline Stop joined an unconfirmed interrupt for session=%s", session_id)
                        if not (context.platform_specific or {}).get("suppress_stop_no_active_notice"):
                            try:
                                await self._say_stop_failed(context, result.get("backend"))
                            except Exception:
                                logger.warning("Failed to send inline joined-interrupt stop notice", exc_info=True)
                    elif "successor_running" in result:
                        # Never the status alone: a Stop that worked can answer "stale_released" too. The message
                        # is used up either way: a Stop that met a Turn must not become the Agent's next input.
                        await self._say_stop_came_late(context, successor_running=result["successor_running"] is True)
                    elif (
                        result.get("status") == "canceled"
                        and not result.get("interrupt_accepted")
                        and not (context.platform_specific or {}).get("suppress_stop_no_active_notice")
                    ):
                        try:
                            await self._say_stop(context, self._t("command.stop.waitCanceled"))
                        except Exception:
                            logger.warning("Failed to send inline wait-stop confirmation", exc_info=True)
                    return True
                code = result.get("code") if isinstance(result, dict) else None
                if code == "not_in_flight":
                    await self._say_stop(context, f"ℹ️ {self._t('command.stop.noActiveSession')}")
                    return True
                reason = result.get("reason") if isinstance(result, dict) else None
                backend = result.get("backend") if isinstance(result, dict) else None
                logger.warning(
                    "Inline Stop failed for session=%s (code=%s, reason=%s, backend=%s)",
                    session_id,
                    code,
                    reason,
                    backend,
                )
                try:
                    await self._say_stop_failed(context, backend)
                except Exception as send_error:
                    logger.error(f"Failed to send inline stop error message: {send_error}", exc_info=True)
                return True
            working_path = self.controller.resolve_agent_run_target(
                context,
                base_session_id=base_session_id,
                create_session=False,
            ).workdir
            composite_key = f"{base_session_id}:{working_path}"
            agent_name = self.controller.resolve_agent_for_context(context)
            from dataclasses import replace

            req_context = replace(context, platform_specific={**(context.platform_specific or {}), "suppress_stop_no_active_notice": True})
            request = AgentRequest(
                context=req_context,
                message="stop",
                user_message="",
                working_path=working_path,
                base_session_id=base_session_id,
                composite_session_id=composite_key,
                session_key=session_key,
            )
            if self._room_stop_closed():
                return True
            try:
                handled = await self.controller.agent_service.handle_stop(agent_name, request)
            except KeyError:
                if (state := _ROOM_STOP_STATE.get()) is None or not state.closed:
                    if state is not None:
                        state.closed = True
                    await self._handle_missing_agent(context, agent_name)
                return True
            if not handled:
                from modules.agents.service import STALE_STOP_REASONS

                if request.stop_failure_reason and request.stop_failure_reason not in STALE_STOP_REASONS:
                    await self._say_stop_failed(context, agent_name)
                else:
                    await self._say_stop(context, f"ℹ️ {self._t('command.stop.noActiveSession')}")
            return True
        except Exception as e:
            logger.error(f"Error handling inline stop: {e}", exc_info=True)
            try:
                await self._say_stop_failed(context)
            except Exception as send_error:
                logger.error(f"Failed to send inline stop error message: {send_error}", exc_info=True)
            return True

    async def _configured_failure_reason(self, context, target, *, backend_missing=False):
        """Render the admitted route, not the raw backend key or archive label."""
        from core.agent_session_context import resolve_context_agent_session_target
        from storage.configured_assistants import assistant_refusal, configured_id, picker_metadata

        resolved = (context.platform_specific or {}).get('resolved_vibe_agent') or {}
        pin = resolve_context_agent_session_target(context) or {}
        backend = resolved.get('backend') or pin.get('agent_backend') or target
        if not configured_id(backend):
            return None
        name = resolved.get('name') or pin.get('agent_name') or target

        def read():
            with self.controller.vibe_agent_store.engine.connect() as conn:
                refusal = assistant_refusal(conn, backend, agent_name=name)
                if refusal is not None:
                    return refusal.render(self._t)
                if not backend_missing:
                    # An unavailable named Agent can still have a healthy backend.
                    return None
                # Saved and enabled but not registered live. Do not say it was removed.
                display = picker_metadata(conn, {backend})[backend]['backend_display_name']
                return self._t('error.agentNotConfigured', agent=display if configured_id(name) else name,
                               backend=display, hint=self._t('error.agentNotConfiguredHint.generic'))

        return await asyncio.to_thread(read)

    async def _handle_missing_agent(
        self,
        context: MessageContext,
        agent_name: str,
        *,
        request: AgentRequest | None = None,
    ) -> None:
        """Notify and, for a dispatched Turn, settle a missing Agent failure."""
        target = agent_name or self.controller.agent_service.default_agent
        backend = self._missing_agent_backend(context, target)
        display_backend = display_name_for_backend(backend) if backend else str(target)
        hint_key = f"error.agentNotConfiguredHint.{backend}" if backend else "error.agentNotConfiguredHint.generic"
        hint = self._t(hint_key)
        configured = await self._configured_failure_reason(context, target, backend_missing=True)
        reason = configured or self._t('error.agentNotConfigured', agent=target, backend=display_backend, hint=hint)
        msg = f"❌ {reason}"
        if request is not None:
            await self._emit_agent_cannot_run(
                context, request, reason, failing_backend=backend or str(target), escape_reason=configured is not None
            )
            return
        await self._get_im_client(context).send_message(context, msg)
        await self._stream_terminal_error(context, msg)

    def _missing_agent_backend(self, context: MessageContext, target: str) -> Optional[str]:
        payload = context.platform_specific or {}
        resolved = payload.get("resolved_vibe_agent")
        if isinstance(resolved, dict) and is_agent_backend(str(resolved.get("backend") or "")):
            return str(resolved["backend"])
        run_target = payload.get("agent_run_target") or payload.get("agent_session_target")
        if isinstance(run_target, dict) and is_agent_backend(str(run_target.get("agent_backend") or "")):
            return str(run_target["agent_backend"])
        if is_agent_backend(str(target)):
            return str(target)
        try:
            agent = self.controller.vibe_agent_store.get(str(target))
        except Exception:
            agent = None
        backend = getattr(agent, "backend", None)
        return str(backend) if is_agent_backend(str(backend)) else None

    async def _inherited_effort_for_model(
        self, backend: str, model: str | None, effort: str | None, *, own_model: str | None = None,
    ) -> str | None:
        """Resolve an inherited effort before pinning the route the header and Turn share.

        ``own_model`` is the model the effort was chosen with: on it, a level nobody states is still that choice.
        """
        if not model or not effort:
            return effort
        from config.v2_config import MODEL_HUB_BACKENDS

        service = getattr(self.controller, "model_hub_service", None)
        read_sources = getattr(service, "read_agent_sources", None)
        hub_agent = None
        if backend in MODEL_HUB_BACKENDS and callable(read_sources):
            try:
                hub_agent = await read_sources(backend, for_picker=False)
            except Exception:
                logger.debug("Model Hub menu unavailable for %s", backend, exc_info=True)

        def read_menu():
            from vibe.api import route_menu_options

            return route_menu_options(
                backend, hub_agent_reader=lambda _backend: hub_agent, cached_only=True,
            )

        try:
            menu = await asyncio.to_thread(read_menu)
        except Exception:
            logger.debug("Cached model menu unavailable for %s", backend, exc_info=True)
            return effort
        entry = next((row for row in menu.get("models", []) if row.get("value") == model), None)
        if entry is None:
            return None if menu.get("authoritative") else effort
        offered = list(entry.get("reasoning_efforts") or [])
        if not offered:
            return effort if entry.get("efforts_unstated") and model == own_model else None
        if effort in offered or effort in (entry.get("effort_aliases") or {}):
            return effort
        from core.session_route_succession import _nearest_effort

        return _nearest_effort(effort, offered)

    async def _succeed_retired_session_route(
        self,
        context: MessageContext,
        row: dict,
        *,
        backend: str,
        vibe_agent: Any,
    ):
        """Move a Session whose stored model or effort left its backend's list to the successor, and say so.

        The row is rewritten, so the Session says it once; the Turn then runs on the successor.
        """

        from core.session_route_succession import retired_route_succession

        session_id = str(row.get("id") or row.get("agent_session_id") or "")
        hub = getattr(self.controller, "model_hub_service", None)
        store = getattr(hub, "store", None)
        read_efforts = getattr(hub, "declared_route_efforts", None)
        succeed = getattr(self.sessions, "succeed_retired_session_route", None)
        if not session_id or vibe_agent is None or store is None or not callable(succeed):
            return None

        def move():
            config = store.load()
            succession = retired_route_succession(
                config,
                backend,
                declared_efforts=(lambda model: read_efforts(config, backend, model)) if callable(read_efforts) else None,
                stored_model=row.get("model"),
                stored_reasoning_effort=row.get("reasoning_effort"),
                agent_model=getattr(vibe_agent, "model", None),
                agent_reasoning_effort=getattr(vibe_agent, "reasoning_effort", None),
            )
            if succession is None:
                return None
            moved = succeed(
                session_id,
                # The route the successors were chosen for: its model and its Agent.
                expected_route={
                    key: row.get(key) for key in ("model", "agent_id", "agent_name", "agent_backend") if key in row
                },
                model=succession.model,
                reasoning_effort=succession.reasoning_effort,
            )
            return succession if moved else None

        try:
            succession = await asyncio.to_thread(move)
        except Exception:
            logger.warning("Could not move Session %s off a retired model", session_id, exc_info=True)
            return None
        if succession is None:
            return None
        payload = context.platform_specific or {}
        rows = [payload.get("agent_session_target"), payload.get("agent_run_target")]
        lines = []
        if succession.model:
            old, new = succession.model
            logger.info("Session %s moves from retired model %s to %s", session_id, old, new)
            for target in rows:
                if isinstance(target, dict) and target.get("model") == old:
                    target["model"] = new
            lines.append(
                self._t("turn.retiredRoute.model", old=old, new=new, backend=display_name_for_backend(backend))
            )
        if succession.reasoning_effort:
            old, new = succession.reasoning_effort
            model = succession.model[1] if succession.model else row.get("model") or vibe_agent.model
            logger.info("Session %s moves from retired effort %s to %s on %s", session_id, old, new, model)
            for target in rows:
                if isinstance(target, dict) and target.get("reasoning_effort") == old:
                    target["reasoning_effort"] = new
            lines.append(self._t("turn.retiredRoute.effort", old=old, new=new, model=model))
        try:
            await self.controller.emit_agent_message(context, "notify", "\n".join(lines))
        except Exception:
            logger.warning("Could not tell Session %s it moved off a retired model", session_id, exc_info=True)
        return succession

    async def _stream_terminal_error(
        self,
        context: MessageContext,
        text: str,
    ) -> None:
        """Surface a synchronous, no-agent-dispatched failure (missing backend,
        a pre-dispatch exception) into the web Chat so the browser shows it
        instead of silently ending the turn with only the user's prompt visible.

        The default Chat send path is now fire-and-forget and renders only
        durable ``message.new`` rows, so we PERSIST the failure as a row (it
        surfaces over the session stream + the inbox). We still forward it to any
        live legacy ``?stream=1`` sink via ``_stream_chunk`` (no-op otherwise).
        """
        try:
            from core.message_mirror import persist_agent_message_async

            # Persisted as ``notify`` → renders as a status box, not an answer;
            # publishes message.new so the async send path surfaces it.
            await persist_agent_message_async(context, "notify", text)
        except Exception:
            logger.debug("failed to persist terminal error row", exc_info=True)
        try:
            from core.message_dispatcher import _stream_chunk

            await _stream_chunk(self.controller, context, text=text, message_id=None, kind="error")
        except Exception:
            logger.debug("failed to stream terminal error chunk", exc_info=True)

    async def _delete_ack(self, channel_id: str, request: AgentRequest):
        """Delete acknowledgement message if it still exists."""
        await self.controller.processing_indicator.delete_ack_message(request, channel_id=channel_id)

    async def _remove_ack_reaction(self, context: MessageContext, request: AgentRequest):
        """Remove acknowledgement reaction / typing indicator if it still exists."""
        await self.controller.processing_indicator.finish(request)

    async def _process_file_attachments(
        self, context: MessageContext, working_path: str
    ) -> Tuple[Optional[List[FileAttachment]], List[str]]:
        """Materialize native files once and preserve ordinary Agent ownership."""

        batch = await self._materialize_file_attachments(context)
        batch.lease.adopt()
        await finish_attachment_cleanup(batch.lease.release)
        processed = list(batch.attachments)
        return (processed if processed else None), list(batch.display_errors)

    async def _materialize_file_attachments(self, context: MessageContext):
        """Return an untransferred lease so admission decides final ownership."""

        if not context.files:
            raise ValueError("attachment materialization requires input files")
        return await InboundAttachmentMaterializer().materialize(
            context,
            self._get_im_client(context),
            language=self._get_lang(),
        )

    @staticmethod
    def _cleanup_partial_attachment(path) -> None:
        if not path:
            return
        try:
            path.unlink(missing_ok=True)
        except Exception as err:
            logger.debug("Failed to remove partial attachment %s: %s", path, err)

    def _append_attachment_errors(self, message: str, errors: List[str]) -> str:
        if not errors:
            return message

        error_block = "\n".join(
            [
                f"[{self._t('error.attachmentDownload.title')}]",
                *[f"- {error}" for error in errors],
            ]
        )
        if not message or not message.strip():
            return error_block
        return f"{message}\n\n{error_block}"

    def _detect_image_mime(self, data: bytes) -> Optional[tuple]:
        """Detect image MIME type from magic bytes.

        Returns:
            (mimetype, extension) tuple if recognized image, else None.
        """
        if len(data) < 12:
            return None
        if data[:3] == b"\xff\xd8\xff":
            return ("image/jpeg", ".jpg")
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return ("image/png", ".png")
        if data[:4] == b"GIF8":
            return ("image/gif", ".gif")
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return ("image/webp", ".webp")
        if data[:2] == b"BM":
            return ("image/bmp", ".bmp")
        return None

    def _sanitize_filename(self, filename: str) -> str:
        """Sanitize filename to be safe for filesystem.

        Args:
            filename: Original filename

        Returns:
            Sanitized filename safe for filesystem
        """
        import re

        # Remove or replace dangerous characters
        # Keep alphanumeric, dots, hyphens, underscores
        safe = re.sub(r"[^\w\-.]", "_", filename)
        # Prevent directory traversal
        safe = safe.replace("..", "_")
        # Limit length
        if len(safe) > 200:
            base, ext = safe.rsplit(".", 1) if "." in safe else (safe, "")
            safe = base[:195] + ("." + ext if ext else "")
        return safe or "unnamed_file"
