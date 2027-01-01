"""Unified polling loop for OpenCode sessions."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from typing import Any, Dict, Optional

from core.backend_failure import emit_backend_failure
from core.handlers.model_hub.async_owner import run_owned_in_thread
from core.handlers.model_hub.retry import RECOVERY_EXHAUSTED_CODE
from core.message_context import build_context_session_key
from core.agent_output import Narration, Reply, ToolActivity, TurnEnd, TurnOutcome, emit_output
from core.message_output import MessageOutput, terminal_output_for, terminal_turn_output
from core.processing_indicator import STOPPED_REACTION_EMOJI
from core.reply_enhancer import process_reply
from storage import turn_speech
from storage.db import get_cached_sqlite_engine
from modules.agents.base import AgentRequest
from modules.agents.model_hub import ModelSupplyRefusal, bind_persisted_launch, gateway_left_behind, launch_for_context
from modules.im import MessageContext
from vibe.i18n import t as i18n_t

from .message_processor import is_empty_terminal_opencode_message
from .restart_resume import agent_session_id, checkpoint as project_resume_checkpoint, logical_turn_id
from .server import OpenCodeGeneration, list_session_messages

logger = logging.getLogger(__name__)

_POLL_INTERVAL_SECONDS = 2.0
_TIMEOUT_ABORT_GRACE_SECONDS = 10.0
# A persistent transport outage (daemon down, non-200 responses) would otherwise
# retry forever and leave the accepted turn unsettled with no message able to
# carry an error. Consecutive failures — never total duration — drive this
# settlement, so an intermittent blip that recovers between polls resets the
# count and never trips it.
_POLL_FAILURE_SETTLE_LIMIT = 10


def _opencode_error_text(error: object) -> str:
    if not isinstance(error, dict):
        return str(error)
    error_name = error.get("name", "UnknownError")
    error_data = error.get("data", {})
    error_message = error_data.get("message", "") if isinstance(error_data, dict) else str(error_data)
    return f"{error_name} - {error_message[:500]}".strip(" -")


def _model_hub_terminal(context: MessageContext, error: object) -> dict[str, Any]:
    """The Hub's own closed 424 envelope, or an empty one: never a guess from an error's words."""

    launch = launch_for_context(context)
    if launch is None or launch.channel != "hub" or launch.backend != "opencode":
        return {}
    if not isinstance(error, dict) or error.get("name") != "APIError":
        return {}
    data = error.get("data")
    if not isinstance(data, dict) or type(data.get("statusCode")) is not int or data["statusCode"] != 424:
        return {}
    body = data.get("responseBody")
    # This is recognition of a small closed envelope, not a response-body limit.
    if not isinstance(body, str) or len(body) > 4096:
        return {}
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    detail = payload.get("error") if isinstance(payload, dict) else None
    return payload if isinstance(detail, dict) and detail.get("type") == detail.get("code") else {}


def _is_model_hub_recovery_exhausted(context: MessageContext, error: object) -> bool:
    """Recognize the Hub's closed terminal, never a retry-looking error string."""

    payload = _model_hub_terminal(context, error)
    return payload.get("type") == "error" and payload["error"].get("code") == RECOVERY_EXHAUSTED_CODE


def _model_hub_supply_refusal(context: MessageContext, error: object) -> ModelSupplyRefusal | None:
    """The gateway's sentence when every provider of the model needs the person; it answers 424 with this code only then."""

    detail = _model_hub_terminal(context, error).get("error") or {}
    message = detail.get("message")
    if detail.get("code") != "mapping_target_unavailable" or not isinstance(message, str) or not message:
        return None
    return ModelSupplyRefusal(message, fixed_in_models=True)


def _was_never_answered(error: object) -> bool:
    """A model request that got no answer at all: OpenCode names no HTTP status for it."""
    data = error.get("data") if isinstance(error, dict) and error.get("name") == "APIError" else None
    return isinstance(data, dict) and data.get("statusCode") is None


def _message_info(message: Dict[str, Any]) -> Dict[str, Any]:
    info = message.get("info")
    return info if isinstance(info, dict) else {}


def _native_session_is_live(
    status: Optional[Dict[str, Any]],
    *,
    status_known: bool = True,
) -> bool:
    """True when OpenCode still owns the turn (busy/retry).

    A successful ``/session/status`` that omits this session is idle
    (``get_session_status`` returns ``None``). An unread or failed status
    (``status_known=False``) is treated as live so an accepted steer is not
    closed during the window where the user message exists and the assistant
    does not.
    """

    if not status_known:
        return True
    if not isinstance(status, dict):
        return False
    return status.get("type") in {"busy", "retry"}


def _has_post_boundary_assistant(
    messages: list[Dict[str, Any]],
    boundary_ids: set[str],
) -> bool:
    return any(
        (info := _message_info(message)).get("id")
        and info.get("id") not in boundary_ids
        and info.get("role") == "assistant"
        for message in messages
    )


def _snapshot_needs_native_liveness(
    messages: list[Dict[str, Any]],
    baseline_message_ids: set[str],
    awaiting_after_ids: Optional[set[str]] = None,
) -> bool:
    """True only when idle vs busy can change which completed assistant settles."""

    if awaiting_after_ids and not _has_post_boundary_assistant(
        messages, awaiting_after_ids
    ):
        return False
    latest_new: Optional[Dict[str, Any]] = None
    for message in reversed(messages):
        info = _message_info(message)
        message_id = info.get("id")
        if not message_id or message_id in baseline_message_ids:
            continue
        latest_new = message
        break
    if latest_new is None:
        return False
    info = _message_info(latest_new)
    if info.get("role") == "assistant" and not info.get("time", {}).get("completed"):
        return False
    return info.get("role") == "user"


def _settlement_assistant_message(
    messages: list[Dict[str, Any]],
    baseline_message_ids: set[str],
    *,
    native_live: bool,
    awaiting_after_ids: Optional[set[str]] = None,
) -> Optional[Dict[str, Any]]:
    """The assistant message that owns this poll's settlement.

    Trailing user injects are not the turn. While the native session is live,
    or an awaiting inject boundary has no post-boundary assistant yet, keep
    the previous completed assistant pending. When idle and the inject has
    produced no new assistant, settle the completed owner behind it.
    """

    if awaiting_after_ids and not _has_post_boundary_assistant(
        messages, awaiting_after_ids
    ):
        return None

    skipped_user = False
    for message in reversed(messages):
        info = _message_info(message)
        message_id = info.get("id")
        if not message_id or message_id in baseline_message_ids:
            continue
        if info.get("role") != "assistant":
            if info.get("role") == "user":
                skipped_user = True
            continue
        if not info.get("time", {}).get("completed"):
            return None
        if skipped_user and native_live:
            return None
        return message
    return None


def restored_platform_from_poll_info(poll_info) -> str:
    snapshot = poll_info.processing_indicator if isinstance(poll_info.processing_indicator, dict) else {}
    platform = str(snapshot.get("platform") or getattr(poll_info, "platform", "") or "")
    if platform:
        return platform
    session_key = str(getattr(poll_info, "session_key", "") or "").strip()
    return session_key.split("::", 1)[0] if "::" in session_key else ""


def _speaks(turn_id: str) -> bool:
    return _began_with(turn_id, "speaks_by_send")


def _began_with(turn_id: str, fact: str) -> bool:
    try:
        return turn_speech.read(get_cached_sqlite_engine(), turn_id, fact)
    except Exception:
        # Without the record its texts are shown, as they always were: twice is better than not at all.
        logger.warning("The way of Turn=%s could not be read", turn_id, exc_info=True)
        return False


def _attach_restored_session_identity(
    platform_specific: dict[str, Any],
    poll_info,
    snapshot: dict[str, Any],
    *,
    platform: str,
) -> None:
    target_session_id = restored_agent_session_id_from_poll_info(poll_info, platform=platform)
    if target_session_id:
        platform_specific.setdefault("agent_session_id", target_session_id)
    steering = snapshot.get("opencode_native_steering")
    logical_turn_id = (
        str(steering.get("logical_turn_id") or "").strip()
        if isinstance(steering, dict)
        else ""
    )
    if logical_turn_id:
        platform_specific.setdefault("turn_token", logical_turn_id)
        if _speaks(logical_turn_id):
            # The Turn goes on as it began, whatever the switch says by now: its texts are steps, and its shell speaks.
            platform_specific["speaks_by_send"] = True
            if _began_with(logical_turn_id, "slip"):
                platform_specific["slip"] = True
            platform_specific.setdefault("vibe_agent_backend", "opencode")


def restored_context_from_poll_info(poll_info) -> MessageContext:
    snapshot = poll_info.processing_indicator if isinstance(poll_info.processing_indicator, dict) else {}
    platform = restored_platform_from_poll_info(poll_info)
    user_id = str(snapshot.get("user_id") or poll_info.user_id or "")
    channel_id = str(snapshot.get("channel_id") or poll_info.channel_id or "")
    context_token = str(snapshot.get("context_token") or getattr(poll_info, "context_token", "") or "")
    platform_specific: dict[str, Any] = {}
    if platform:
        platform_specific["platform"] = platform
    if snapshot.get("is_dm") is not None:
        platform_specific["is_dm"] = bool(snapshot.get("is_dm"))
    elif platform in {"telegram", "wechat"} and user_id and user_id == channel_id:
        platform_specific["is_dm"] = True
    if context_token:
        platform_specific["context_token"] = context_token
    _attach_restored_session_identity(platform_specific, poll_info, snapshot, platform=platform)
    return MessageContext(
        user_id=user_id,
        channel_id=channel_id,
        platform=platform or None,
        thread_id=snapshot.get("thread_id") or poll_info.thread_id or None,
        message_id=snapshot.get("message_id") or None,
        platform_specific=platform_specific or None,
    )


def restored_session_key_from_poll_info(poll_info, *, context: Optional[MessageContext] = None) -> str:
    session_key = str(getattr(poll_info, "session_key", "") or "").strip()
    if session_key:
        return session_key
    restored_context = context or restored_context_from_poll_info(poll_info)
    return build_context_session_key(
        restored_context,
        platform=poll_info.platform or restored_context.platform,
        settings_key=poll_info.settings_key,
    )


def restored_agent_session_id_from_poll_info(
    poll_info,
    *,
    platform: Optional[str] = None,
) -> Optional[str]:
    indicator = (
        poll_info.processing_indicator
        if isinstance(poll_info.processing_indicator, dict)
        else {}
    )
    steering_snap = indicator.get("opencode_native_steering")
    target = (
        str(steering_snap.get("target_session_id") or "").strip()
        if isinstance(steering_snap, dict)
        else ""
    )
    if target:
        return target
    resolved_platform = platform if platform is not None else restored_platform_from_poll_info(poll_info)
    if resolved_platform == "avibe":
        return str(getattr(poll_info, "base_session_id", "") or "").strip() or None
    return None


def restored_request_from_poll_info(agent, poll_info) -> AgentRequest:
    """Rebuild the request that owns a restored poll's indicator lifecycle."""

    snapshot = poll_info.processing_indicator or {
        "platform": poll_info.platform,
        "user_id": poll_info.user_id,
        "channel_id": poll_info.channel_id,
        "thread_id": poll_info.thread_id,
        "context_token": getattr(poll_info, "context_token", ""),
        "ack_reaction_message_id": poll_info.ack_reaction_message_id,
        "ack_reaction_emoji": poll_info.ack_reaction_emoji,
        "typing_indicator_active": bool(getattr(poll_info, "typing_indicator_active", False)),
    }
    handle = agent.controller.processing_indicator.handle_from_snapshot(snapshot)
    context = handle.context
    platform = restored_platform_from_poll_info(poll_info) or str(context.platform or "")
    platform_specific = dict(context.platform_specific or {})
    _attach_restored_session_identity(platform_specific, poll_info, snapshot, platform=platform)
    if platform_specific:
        context.platform_specific = platform_specific
    return AgentRequest(
        context=context,
        message="",
        user_message="",
        working_path=poll_info.working_path,
        base_session_id=poll_info.base_session_id,
        composite_session_id=f"{poll_info.base_session_id}:{poll_info.working_path}",
        session_key=restored_session_key_from_poll_info(poll_info, context=context),
        processing_indicator=handle,
        ack_message_id=handle.ack_message_id,
        ack_reaction_message_id=handle.ack_reaction_message_id,
        ack_reaction_emoji=handle.ack_reaction_emoji,
        terminal_reaction_message_id=handle.terminal_reaction_message_id,
        typing_indicator_active=handle.typing_indicator_active,
    )


class OpenCodePollLoop:
    def __init__(self, agent):
        self._agent = agent
        self._resuming: set[asyncio.Task] = set()

    def _t(self, key: str, **kwargs) -> str:
        controller = getattr(self._agent, "controller", None)
        translate = getattr(controller, "_t", None)
        if callable(translate):
            return str(translate(key, **kwargs))
        config = getattr(controller, "config", None)
        lang = getattr(config, "language", "en")
        return str(i18n_t(key, lang, **kwargs))

    async def _record_model_hub_failure(self, context: MessageContext, diagnostic: str) -> None:
        record_failure = getattr(self._agent, "record_model_hub_native_failure", None)
        if callable(record_failure):
            await record_failure(context, diagnostic)

    async def _native_session_is_live(
        self,
        server: OpenCodeGeneration,
        session_id: str,
        directory: str,
    ) -> bool:
        snapshot_live = getattr(server, "last_list_native_live", None)
        if isinstance(snapshot_live, bool):
            return snapshot_live
        reader = getattr(server, "get_session_status", None)
        if not callable(reader):
            return True
        try:
            status = await reader(session_id, directory)
        except Exception as err:
            logger.debug(
                "OpenCode session status unavailable for %s: %s",
                session_id,
                err,
            )
            return True
        return _native_session_is_live(status)

    async def _settle_poll_transport_failure(
        self,
        *,
        request: AgentRequest,
        server: OpenCodeGeneration,
        session_id: str,
        working_path: str,
        failures: int,
    ) -> None:
        diagnostic = (
            f"OpenCode poll failed {failures} consecutive times; "
            "runtime is unreachable"
        )
        logger.warning(
            "OpenCode poll transport failures settled: session=%s failures=%s; aborting native turn",
            session_id,
            failures,
        )
        try:
            await asyncio.wait_for(
                server.abort_session(session_id, working_path),
                timeout=_TIMEOUT_ABORT_GRACE_SECONDS,
            )
        except Exception as abort_err:
            logger.error(
                "Failed to abort unreachable OpenCode session %s within %.0fs: %s",
                session_id,
                _TIMEOUT_ABORT_GRACE_SECONDS,
                abort_err,
            )
        await self._record_model_hub_failure(request.context, diagnostic)
        await emit_backend_failure(
            self._agent.controller,
            request.context,
            "opencode",
            diagnostic,
            display_text=self._t(
                "error.opencodePollTransportFailure",
                count=failures,
            ),
            request=request,
        )

    async def _waits_for_its_model(
        self, server: OpenCodeGeneration, session_id: str, directory: str, messages: list[Dict[str, Any]],
    ) -> bool:
        """Whether the last model request failed and OpenCode waits to repeat it, so that no command of the Turn runs.

        A subagent asks in a session of its own while its parent's tool call goes on; it counts once nothing else runs.
        """
        running = [
            part for message in messages for part in message.get("parts") or []
            if part.get("type") == "tool" and (part.get("state") or {}).get("status") in {"pending", "running"}
        ]
        children = [((part.get("state") or {}).get("metadata") or {}).get("sessionId") for part in running]
        try:
            for waiting in children or [session_id]:
                status = await server.get_session_status(waiting, directory) if waiting else None
                if not isinstance(status, dict) or status.get("type") != "retry":
                    return False
        except Exception as err:
            logger.debug("OpenCode session status unavailable for %s: %s", session_id, err)
            return False
        return True

    async def _settle_lost_gateway(
        self, request: AgentRequest, server: OpenCodeGeneration, session_id: str, working_path: str, poll_info: Any,
    ) -> None:
        logger.warning("OpenCode session %s asks the Model Hub gateway of an earlier start; ending its turn", session_id)
        try:
            await asyncio.wait_for(server.abort_session(session_id, working_path), timeout=_TIMEOUT_ABORT_GRACE_SECONDS)
        except Exception as err:
            logger.warning("Failed to abort OpenCode session %s: %s", session_id, err)
        turns = self._agent.controller.session_turns

        def end():
            return turns.fail_restored_backend_turn_async(
                logical_turn_id(poll_info), backend="opencode", reason="gateway_left_behind", notify_interrupted=True,
                resume_successors=False,
            )

        async def end_surely() -> bool:
            try:
                return await end()
            except Exception:
                logger.warning("OpenCode session %s: its turn could not be ended yet; once more", session_id, exc_info=True)
            try:
                await end()
            except Exception:
                logger.exception("OpenCode session %s: the end of its turn stays owed", session_id)
            return True  # Whatever is owed, the waiting message goes: nobody else would let it go.

        ending = asyncio.ensure_future(end_surely())

        async def resume() -> None:
            if await ending and not turns._shutting_down:
                await turns._resume_post_terminal(agent_session_id(poll_info))

        def released(_poll: asyncio.Task) -> None:
            waiting = asyncio.create_task(resume())
            self._resuming.add(waiting)
            waiting.add_done_callback(self._resuming.discard)

        # The next message starts once the Turn has ended and this poll has let go of the session: earlier it would cancel
        # this poll, and the line for the person with it. One that comes in just now cannot cancel that line either.
        asyncio.current_task().add_done_callback(released)
        await asyncio.shield(ending)
        await self.remove_restored_ack(poll_info)

    def _build_restored_handle(self, poll_info):
        return restored_request_from_poll_info(self._agent, poll_info).processing_indicator

    def _build_restored_context(self, poll_info):
        return self._build_restored_handle(poll_info).context

    def _build_restored_ack_request(self, poll_info) -> AgentRequest:
        return restored_request_from_poll_info(self._agent, poll_info)

    async def remove_restored_ack(self, poll_info) -> None:
        await self._agent._remove_ack_reaction(self._build_restored_ack_request(poll_info))

    def _fallback_extract_text(
        self,
        messages: list[Dict[str, Any]],
        baseline_message_ids: set[str],
        last_message_id: Optional[str] = None,
        emitted_message_ids: Optional[set[str]] = None,
    ) -> Optional[str]:
        """Walk backward through messages to find response text.

        When the last completed message has no text parts (e.g. it only
        contains tool calls or step markers), search earlier messages for the
        actual assistant response text. Messages in *emitted_message_ids* are
        skipped so text already sent to the user is not re-sent as the final
        result.
        """
        skip_ids: set[str] = set()
        if last_message_id:
            skip_ids.add(last_message_id)
        if emitted_message_ids:
            skip_ids.update(emitted_message_ids)

        for message in reversed(messages):
            info = message.get("info", {})
            msg_id = info.get("id")
            if not msg_id or msg_id in baseline_message_ids:
                continue
            if info.get("role") != "assistant":
                continue
            if msg_id in skip_ids:
                continue
            text = self._agent._extract_response_text(message)
            if text:
                logger.info(
                    "Fallback: found response text in message %s instead of last message %s",
                    msg_id,
                    last_message_id,
                )
                return text
        return None

    async def _settle_final_text(
        self,
        context: MessageContext,
        session_id: str,
        messages: list[Dict[str, Any]],
        baseline_message_ids: set[str],
        settlement_message: Dict[str, Any],
        emitted_message_ids: set[str],
    ) -> str:
        """Final text for the settlement message, keeping superseded replies.

        A steer injected while the model is finishing a text reply moves the
        settlement to the reply that answers the steer. Every completed reply
        that is not a tool-calls step is a reply all the same
        (docs/plans/reply-and-turn-end.md). A silent settlement takes the last
        visible reply. A restored poll skips only delivered replies.
        """

        settlement_id = _message_info(settlement_message).get("id")
        emittable = []
        for message in messages:
            info = _message_info(message)
            message_id = info.get("id")
            if message_id == settlement_id:
                break
            if (
                not message_id
                or message_id in baseline_message_ids
                or message_id in emitted_message_ids
                or info.get("role") != "assistant"
                or not info.get("time", {}).get("completed")
                or info.get("finish") == "tool-calls"
                or info.get("error")
                or info.get("summary")
            ):
                continue
            text = self._agent._extract_response_text(message)
            if text:
                parsed = process_reply(text, include_quick_replies=False, keep_file_links=True)
                if parsed.visible_text.strip():
                    emittable.append((message_id, text))

        final_text = self._agent._extract_response_text(settlement_message)
        parsed_final = process_reply(
            final_text or "", include_quick_replies=False, keep_file_links=True,
        )
        if not parsed_final.visible_text.strip() and emittable:
            _, final_text = emittable.pop()
        for message_id, text in emittable:
            logger.info(
                "Emitting superseded OpenCode reply %s before settling on %s",
                message_id,
                settlement_id,
            )
            receipt = await emit_output(
                self._agent.controller,
                context,
                # OpenCode's message id: two replies with the same text stay two
                # deliveries, and a restored poll's replay of one stays one.
                Reply(
                    text,
                    output=MessageOutput(
                        completes_turn=False, completes_run=False, idempotency_key=str(message_id)
                    ),
                ),
            )
            if not receipt.delivered:
                logger.warning(
                    "OpenCode reply %s was not delivered; it stays unrecorded as emitted",
                    message_id,
                )
                continue
            emitted_message_ids.add(message_id)
            await self._persist_emitted_assistant_messages(session_id, emitted_message_ids)
        return final_text

    async def _persist_emitted_assistant_messages(
        self, session_id: str, emitted_message_ids: set[str]
    ) -> None:
        """Record delivered assistant messages so a restored poll skips them."""

        update_active_poll = getattr(
            getattr(self._agent, "sessions", None), "update_active_poll_state", None
        )
        if callable(update_active_poll):
            await run_owned_in_thread(
                update_active_poll, session_id, emitted_assistant_messages=sorted(emitted_message_ids)
            )

    async def _emit_tool_activity(
        self,
        *,
        context: MessageContext,
        session_id: str,
        working_path: str,
        tool_name: str,
        tool_input: Dict[str, Any],
        seen_tool_calls: set[str],
        poll_info: Any = None,
    ) -> None:
        def _relative_path(path: str) -> str:
            return self._agent._to_relative_path(path, working_path)

        if poll_info is None:
            toolcall = self._agent._get_formatter(context).format_toolcall(
                tool_name,
                tool_input,
                get_relative_path=_relative_path,
            )
            await emit_output(self._agent.controller, context, ToolActivity(toolcall))
            return

        poll_info.seen_tool_calls = list(seen_tool_calls)
        await run_owned_in_thread(
            self._agent.sessions.update_active_poll_state,
            session_id,
            seen_tool_calls=poll_info.seen_tool_calls,
        )
        if tool_name not in ("read", "write", "edit", "bash", "shell", "glob", "grep"):
            return
        tool_summary = f"`{tool_name}`"
        if tool_name in ("bash", "shell"):
            cmd = tool_input.get("command", "")
            if cmd:
                cmd_preview = cmd[:50] + "..." if len(cmd) > 50 else cmd
                tool_summary = f"`{tool_name}`: `{cmd_preview}`"
        elif tool_name in ("read", "write", "edit"):
            path = tool_input.get("file_path") or tool_input.get("path", "")
            if path:
                tool_summary = f"`{tool_name}`: `{_relative_path(path)}`"
        await emit_output(self._agent.controller, context, ToolActivity(tool_summary))

    async def _poll_until_terminal(
        self,
        *,
        request: AgentRequest,
        server: OpenCodeGeneration,
        session_id: str,
        working_path: str,
        baseline_message_ids: set[str],
        seen_tool_calls: set[str],
        emitted_assistant_messages: set[str],
        poll_info: Any = None,
        resume_poll_info: Any = None,
    ) -> tuple[Optional[Dict[str, Any]], list[Dict[str, Any]]]:
        restored = poll_info is not None
        checkpoint_owner = poll_info or resume_poll_info
        last_resume_progress_mark: str | None = None
        context = request.context
        poll_iter = 0
        poll_failures = 0
        refused: set[str] = set()
        refuse = getattr(server, "refuse_pending_permissions", None)
        # Taken over from an Avibe that is gone, and asking for its model there: no answer can come any more.
        gateway_lost = restored and bool(logical_turn_id(poll_info)) and gateway_left_behind(
            self._agent.controller, launch_for_context(context))

        while True:
            poll_iter += 1
            try:
                messages = await list_session_messages(
                    server,
                    session_id,
                    working_path,
                    stop_at_ids=baseline_message_ids or None,
                )
                poll_failures = 0
                if checkpoint_owner is not None:
                    try:
                        projected = await run_owned_in_thread(
                            project_resume_checkpoint,
                            checkpoint_owner,
                            messages,
                            baseline_message_ids=baseline_message_ids,
                        )
                    except Exception:
                        logger.warning(
                            "Failed to project OpenCode resume progress for %s",
                            session_id,
                            exc_info=True,
                        )
                        projected = None
                    progress_mark = (
                        str(projected.get("progress_mark") or "")
                        if projected is not None
                        else ""
                    )
                    # Pending and running share a progress mark. The process
                    # may first be visible on a later poll of the same call.
                    if projected and messages and projected["observed_started_effect_count"]:
                        try:
                            observe = getattr(server, "observe_running_shell", None)
                            if (callable(observe) and projected["native_session_id"] == session_id
                                    and projected["native_generation_id"] == server.generation_id):
                                indicator = checkpoint_owner.processing_indicator or {}
                                wire = indicator.get("opencode_attempt") or projected["start_attempt_id"]
                                if wire:
                                    await observe(session_id, wire, messages[-1])
                        except Exception:
                            # Missing process evidence only rules out a later restart.
                            logger.debug("No OpenCode shell witness for session %s", session_id)
                    if projected is not None and progress_mark != last_resume_progress_mark:
                        writer = getattr(
                            getattr(self._agent.controller, "session_turns", None),
                            "record_turn_resume_checkpoint",
                            None,
                        )
                        if callable(writer):
                            try:
                                await writer(projected)
                                last_resume_progress_mark = progress_mark
                            except Exception:
                                logger.warning(
                                    "Failed to persist OpenCode resume progress for %s",
                                    session_id,
                                    exc_info=True,
                                )
                if poll_iter % 5 == 0:
                    last_info = messages[-1].get("info", {}) if messages else {}
                    logger.info(
                        "OpenCode %spoll heartbeat %s iter=%s last=%s role=%s completed=%s finish=%s error=%s",
                        "restored " if restored else "",
                        session_id,
                        poll_iter,
                        last_info.get("id"),
                        last_info.get("role"),
                        bool(last_info.get("time", {}).get("completed")),
                        last_info.get("finish"),
                        bool(last_info.get("error")),
                    )
            except Exception as poll_err:
                poll_failures += 1
                if poll_failures >= _POLL_FAILURE_SETTLE_LIMIT:
                    await self._settle_poll_transport_failure(
                        request=request,
                        server=server,
                        session_id=session_id,
                        working_path=working_path,
                        failures=poll_failures,
                    )
                    if restored:
                        await self.remove_restored_ack(poll_info)
                    return None, []
                if isinstance(poll_err, asyncio.TimeoutError):
                    logger.warning(
                        "Timed out polling %sOpenCode messages",
                        "restored " if restored else "",
                    )
                else:
                    logger.warning(
                        "Failed to poll OpenCode messages%s: %s",
                        " (restored)" if restored else "",
                        poll_err,
                    )
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                continue

            for message in messages:
                info = message.get("info", {})
                message_id = info.get("id")
                if not message_id or message_id in baseline_message_ids or info.get("role") != "assistant":
                    continue

                for part in message.get("parts", []) or []:
                    if part.get("type") != "tool":
                        continue
                    call_key = part.get("callID") or part.get("id")
                    if not call_key or call_key in seen_tool_calls:
                        continue
                    tool_name = part.get("tool") or "tool"
                    tool_state = part.get("state") or {}
                    tool_input = tool_state.get("input") or {}

                    if tool_name == "question" and tool_state.get("status") != "completed":
                        notice_key = (
                            "error.opencodeQuestionToolDisabledRestored"
                            if restored
                            else "error.opencodeQuestionToolDisabled"
                        )
                        logger.warning(
                            "Aborting %sOpenCode session %s after disabled question tool call",
                            "restored " if restored else "",
                            session_id,
                        )
                        await emit_output(
                            self._agent.controller,
                            context,
                            TurnEnd(
                                outcome=TurnOutcome.FAILED,
                                text=self._t(notice_key),
                                output=terminal_turn_output() if restored else terminal_output_for(request),
                            ),
                        )
                        try:
                            await server.abort_session(session_id, working_path)
                        except Exception as abort_err:
                            logger.warning("Failed to abort disabled question session %s: %s", session_id, abort_err)
                        if restored:
                            await self.remove_restored_ack(poll_info)
                        return None, []

                    if not isinstance(tool_input, dict):
                        # OpenCode 2 streams a partial JSON string while a tool
                        # call is still being written. Wait for the normalized
                        # object so the complete activity can be emitted once.
                        continue
                    seen_tool_calls.add(call_key)
                    await self._emit_tool_activity(
                        context=context,
                        session_id=session_id,
                        working_path=working_path,
                        tool_name=tool_name,
                        tool_input=tool_input,
                        seen_tool_calls=seen_tool_calls,
                        poll_info=poll_info,
                    )

                if (
                    info.get("time", {}).get("completed")
                    and message_id not in emitted_assistant_messages
                    and info.get("finish") == "tool-calls"
                ):
                    text = self._agent._extract_response_text(message)
                    if text:
                        await emit_output(self._agent.controller, context, Narration(text))
                    emitted_assistant_messages.add(message_id)
                    if restored:
                        poll_info.emitted_assistant_messages = sorted(emitted_assistant_messages)
                    await self._persist_emitted_assistant_messages(
                        session_id, emitted_assistant_messages
                    )

            if messages:
                awaiting_after_ids = getattr(
                    getattr(server, "_state", None),
                    "awaiting_after_message_ids",
                    None,
                )
                native_live = False
                if _snapshot_needs_native_liveness(
                    messages, baseline_message_ids, awaiting_after_ids
                ):
                    native_live = await self._native_session_is_live(
                        server,
                        session_id,
                        working_path,
                    )
                last_message = _settlement_assistant_message(
                    messages,
                    baseline_message_ids,
                    native_live=native_live,
                    awaiting_after_ids=awaiting_after_ids,
                )
                last_info = _message_info(last_message) if last_message else {}
                if (
                    last_message is not None
                    and last_info.get("id")
                    and (last_info.get("time") or {}).get("completed")
                    and (last_info.get("error") or last_info.get("finish") != "tool-calls")
                ):
                    if gateway_lost and _was_never_answered(last_info.get("error")):
                        await self._settle_lost_gateway(request, server, session_id, working_path, poll_info)
                        return None, []
                    return last_message, messages

            # A permission can arrive after tool activity has already been emitted,
            # including before the service restarted. Never key this on seen_tool_calls.
            if callable(refuse):
                try:
                    failed = await refuse(session_id, working_path, refused)
                except Exception:
                    # An unavailable list is not evidence of a pending permission.
                    failed = None
                if failed:
                    try:
                        await asyncio.wait_for(
                            server.abort_session(session_id, working_path), timeout=_TIMEOUT_ABORT_GRACE_SECONDS,
                        )
                    except Exception:
                        logger.warning("Failed to abort OpenCode after a permission failure")
                    diagnostic = f"permission: {failed}" if failed != "permission" else failed
                    await emit_backend_failure(
                        self._agent.controller, context, "opencode", diagnostic,
                        display_text=self._t("error.opencodeBackendError", error=diagnostic), request=request,
                    )
                    if restored:
                        await self.remove_restored_ack(poll_info)
                    return None, []

            if gateway_lost and await self._waits_for_its_model(
                server, session_id, working_path,
                [message for message in messages if _message_info(message).get("id") not in baseline_message_ids],
            ):
                await self._settle_lost_gateway(request, server, session_id, working_path, poll_info)
                return None, []
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)

    async def _emit_terminal_message_error(
        self,
        *,
        request: AgentRequest,
        context: MessageContext,
        session_id: str,
        last_info: Dict[str, Any],
        msg_error: object,
    ) -> None:
        refusal = _model_hub_supply_refusal(context, msg_error)
        diagnostic = str(refusal) if refusal is not None else _opencode_error_text(msg_error)
        hub_recovery_ended = _is_model_hub_recovery_exhausted(context, msg_error)
        logger.warning(
            "OpenCode message error detected for %s: %s",
            session_id,
            diagnostic[:200],
        )
        await self._record_model_hub_failure(context, diagnostic)
        message = (
            self._t("modelHub.recovery.ended")
            if hub_recovery_ended
            else diagnostic if refusal is not None
            else self._t("error.opencodeBackendError", error=diagnostic)
        )
        await emit_backend_failure(
            self._agent.controller,
            context,
            "opencode",
            diagnostic,
            display_text=message,
            request=request,
            failure_id=str(last_info.get("id") or ""),
            cause=refusal,
        )

    async def _extract_terminal_reply_text(
        self,
        *,
        context: MessageContext,
        session_id: str,
        messages: list[Dict[str, Any]],
        baseline_message_ids: set[str],
        last_message: Dict[str, Any],
        emitted_assistant_messages: set[str],
        restored: bool = False,
        model_dict: Optional[Dict[str, str]] = None,
        reasoning_effort: Optional[str] = None,
    ) -> Optional[str]:
        last_info = _message_info(last_message)
        last_id = last_info.get("id")
        final_text = await self._settle_final_text(
            context,
            session_id,
            messages,
            baseline_message_ids,
            last_message,
            emitted_assistant_messages,
        )
        if not final_text and last_id:
            logger.warning(
                "%sLast message %s has no text parts (finish=%s); "
                "searching earlier messages for response text",
                "Restored poll: " if restored else "",
                last_id,
                last_info.get("finish"),
            )
            final_text = self._fallback_extract_text(
                messages,
                baseline_message_ids,
                last_message_id=last_id,
                emitted_message_ids=emitted_assistant_messages,
            )
        if not final_text and is_empty_terminal_opencode_message(last_message):
            if restored:
                logger.warning("Restored OpenCode session %s completed without text/error", session_id)
            else:
                logger.warning(
                    "OpenCode session %s completed without text/error (provider=%s model=%s variant=%s)",
                    session_id,
                    (model_dict or {}).get("providerID"),
                    (model_dict or {}).get("modelID"),
                    reasoning_effort,
                )
        return final_text

    async def run_prompt_poll(
        self,
        request: AgentRequest,
        server: OpenCodeGeneration,
        session_id: str,
        *,
        model_dict: Optional[Dict[str, str]],
        reasoning_effort: Optional[str],
        baseline_message_ids: set[str],
        poll_info: Any = None,
    ) -> tuple[Optional[str], bool]:
        emitted_assistant_messages: set[str] = set()
        last_message, messages = await self._poll_until_terminal(
            request=request,
            server=server,
            session_id=session_id,
            working_path=request.working_path,
            baseline_message_ids=baseline_message_ids,
            seen_tool_calls=set(),
            emitted_assistant_messages=emitted_assistant_messages,
            resume_poll_info=poll_info,
        )
        if last_message is None:
            return None, False
        last_info = _message_info(last_message)
        msg_error = last_info.get("error")
        if msg_error:
            await self._emit_terminal_message_error(
                request=request,
                context=request.context,
                session_id=session_id,
                last_info=last_info,
                msg_error=msg_error,
            )
            return None, False
        final_text = await self._extract_terminal_reply_text(
            context=request.context,
            session_id=session_id,
            messages=messages,
            baseline_message_ids=baseline_message_ids,
            last_message=last_message,
            emitted_assistant_messages=emitted_assistant_messages,
            model_dict=model_dict,
            reasoning_effort=reasoning_effort,
        )
        return final_text, True

    async def run_restored_poll_loop(self, poll_info, server: OpenCodeGeneration) -> bool:
        session_id = poll_info.opencode_session_id
        restored_request = self._build_restored_ack_request(poll_info)
        context = restored_request.context
        processing_snapshot = (
            poll_info.processing_indicator if isinstance(poll_info.processing_indicator, dict) else {}
        )
        bind_persisted_launch(context, processing_snapshot.get("model_hub_launch"))

        baseline_message_ids = set(poll_info.baseline_message_ids)
        seen_tool_calls = set(poll_info.seen_tool_calls)
        emitted_assistant_messages = set(poll_info.emitted_assistant_messages)
        started_at = time.monotonic()

        try:
            last_message, messages = await self._poll_until_terminal(
                request=restored_request,
                server=server,
                session_id=session_id,
                working_path=poll_info.working_path,
                baseline_message_ids=baseline_message_ids,
                seen_tool_calls=seen_tool_calls,
                emitted_assistant_messages=emitted_assistant_messages,
                poll_info=poll_info,
            )
            if last_message is None:
                return True
            return await self._settle_restored_terminal_message(
                poll_info,
                restored_request,
                context,
                messages,
                baseline_message_ids,
                last_message,
                emitted_assistant_messages,
                started_at=started_at,
            )
        except asyncio.CancelledError:
            logger.info(f"Restored OpenCode poll cancelled for {poll_info.base_session_id}")
            stopped_by_user = self._agent.consume_user_stop_intent(poll_info.base_session_id)
            await self._agent._remove_ack_reaction(
                restored_request,
                terminal_emoji=STOPPED_REACTION_EMOJI if stopped_by_user else None,
            )
            raise
        except Exception as e:
            error_name = type(e).__name__
            error_details = str(e).strip()
            error_text = f"{error_name}: {error_details}" if error_details else error_name

            logger.error(f"Restored OpenCode poll failed: {error_text}", exc_info=True)
            await self._record_model_hub_failure(context, error_text)
            try:
                await server.abort_session(session_id, poll_info.working_path)
            except Exception as abort_err:
                logger.warning(f"Failed to abort OpenCode session after error: {abort_err}")

            await self.remove_restored_ack(poll_info)

            message = f"Restored OpenCode session failed: {error_text}"
            await emit_backend_failure(
                self._agent.controller,
                context,
                "opencode",
                error_text,
                display_text=message,
                request=restored_request,
                failure_id=session_id,
            )
            return True

    async def _settle_restored_terminal_message(
        self,
        poll_info,
        restored_request: AgentRequest,
        context: MessageContext,
        messages: list[Dict[str, Any]],
        baseline_message_ids: set[str],
        last_message: Optional[Dict[str, Any]],
        emitted_assistant_messages: set[str],
        *,
        started_at: float,
    ) -> bool:
        session_id = poll_info.opencode_session_id
        last_info = _message_info(last_message) if last_message else {}
        msg_error = last_info.get("error")
        if msg_error:
            await self._emit_terminal_message_error(
                request=restored_request,
                context=context,
                session_id=session_id,
                last_info=last_info,
                msg_error=msg_error,
            )
            await self.remove_restored_ack(poll_info)
            return True

        final_text = (
            await self._extract_terminal_reply_text(
                context=context,
                session_id=session_id,
                messages=messages,
                baseline_message_ids=baseline_message_ids,
                last_message=last_message,
                emitted_assistant_messages=emitted_assistant_messages,
                restored=True,
            )
            if last_message is not None
            else None
        )

        last_message_id = str(last_info.get("id") or "").strip()
        result_output = (
            MessageOutput(
                completes_turn=True,
                completes_run=True,
                idempotency_key=f"opencode-restored-result:{session_id}:{last_message_id}",
            )
            if last_message_id
            else terminal_turn_output()
        )

        if final_text:
            await self._agent.emit_result_message(
                context,
                final_text,
                subtype="success",
                started_at=started_at,
                parse_mode="markdown",
                output=result_output,
            )
        else:
            await self._agent.emit_result_message(
                context,
                "(No response from OpenCode)",
                subtype="warning",
                started_at=started_at,
                output=result_output,
            )

        await self.remove_restored_ack(poll_info)
        return True
