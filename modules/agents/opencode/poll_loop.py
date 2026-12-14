"""Unified polling loop for OpenCode sessions."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from typing import Any, Dict, Optional

from core.backend_failure import emit_backend_failure
from core.handlers.model_hub.retry import RECOVERY_EXHAUSTED_CODE
from core.message_context import build_context_session_key
from core.agent_output import Narration, Notice, Reply, ToolActivity, TurnEnd, TurnOutcome, emit_output
from core.message_output import MessageOutput, terminal_output_for, terminal_turn_output
from core.processing_indicator import STOPPED_REACTION_EMOJI
from core.reply_enhancer import strip_silent_blocks
from modules.agents.base import AgentRequest
from modules.agents.model_hub import bind_persisted_launch, launch_for_context
from modules.im import MessageContext
from vibe.i18n import t as i18n_t

from .message_processor import is_empty_terminal_opencode_message
from .server import OpenCodeGeneration, list_session_messages
from .session import newest_native_message_id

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


def _is_model_hub_recovery_exhausted(context: MessageContext, error: object) -> bool:
    """Recognize the Hub's closed terminal, never a retry-looking error string."""

    launch = launch_for_context(context)
    if launch is None or launch.channel != "hub" or launch.backend != "opencode":
        return False
    if not isinstance(error, dict) or error.get("name") != "APIError":
        return False
    data = error.get("data")
    if not isinstance(data, dict) or type(data.get("statusCode")) is not int or data["statusCode"] != 424:
        return False
    body = data.get("responseBody")
    # This is recognition of a small closed envelope, not a response-body limit.
    if not isinstance(body, str) or len(body) > 4096:
        return False
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return False
    if not isinstance(payload, dict) or payload.get("type") != "error":
        return False
    detail = payload.get("error")
    return (
        isinstance(detail, dict)
        and detail.get("type") == RECOVERY_EXHAUSTED_CODE
        and detail.get("code") == RECOVERY_EXHAUSTED_CODE
    )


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


def _attach_restored_session_identity(
    platform_specific: dict[str, Any],
    poll_info,
    snapshot: dict[str, Any],
    *,
    platform: str,
) -> None:
    steering = snapshot.get("opencode_native_steering")
    target_session_id = (
        str(steering.get("target_session_id") or "").strip()
        if isinstance(steering, dict)
        else ""
    )
    if not target_session_id and platform == "avibe":
        target_session_id = str(getattr(poll_info, "base_session_id", "") or "").strip()
    if target_session_id:
        platform_specific.setdefault("agent_session_id", target_session_id)
    logical_turn_id = (
        str(steering.get("logical_turn_id") or "").strip()
        if isinstance(steering, dict)
        else ""
    )
    if logical_turn_id:
        platform_specific.setdefault("turn_token", logical_turn_id)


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


def restored_agent_session_id_from_poll_info(poll_info) -> Optional[str]:
    """Resolve the owning Avibe session ID for a restored poll (steering snapshot > Web fallback > IM None)."""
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
    if restored_platform_from_poll_info(poll_info) == "avibe":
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

    async def _observe_native_continuity_evidence(
        self,
        *,
        agent_session_id: Optional[str],
        native_session_id: str,
        server: OpenCodeGeneration,
        messages: list[dict[str, Any]],
        baseline_message_ids: set[str],
        last_recorded_id: Optional[str],
    ) -> Optional[str]:
        """Persist continuity as soon as any real native message of this turn is observed."""
        record_checkpoint = getattr(self._agent, "_record_continuity_checkpoint", None)
        if not callable(record_checkpoint):
            return last_recorded_id
        native_id = newest_native_message_id(messages, baseline_message_ids)
        if not native_id or native_id == last_recorded_id:
            return last_recorded_id
        result = record_checkpoint(agent_session_id or None, native_session_id, server, native_id)
        if inspect.isawaitable(result):
            await result
        return native_id

    def _poll_agent_session_id(self, request: AgentRequest) -> Optional[str]:
        session_mgr = getattr(self._agent, "_session_manager", None)
        getter = getattr(session_mgr, "get_agent_session_id", None)
        return (
            (getter(request.base_session_id) if callable(getter) else None)
            or str((request.context.platform_specific or {}).get("agent_session_id") or "")
            or None
        )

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
        (docs/plans/reply-and-turn-end.md): the last visible one rides the
        settlement, earlier visible ones are delivered first as replies that do
        not end the Turn, and a silent reply never displaces a visible one.
        A reply's id is recorded as emitted, and persisted so a restored poll does
        not deliver it again, only once the dispatcher returned delivery evidence;
        a reply whose every send failed is not retried (the dispatcher already
        told the user), and the Turn still ends.
        """

        settlement_id = _message_info(settlement_message).get("id")
        replies: list[tuple[str, str]] = []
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
                replies.append((message_id, text))

        final_text = self._agent._extract_response_text(settlement_message)
        visible = [
            (message_id, text)
            for message_id, text in replies
            if strip_silent_blocks(text).strip()
        ]
        if not strip_silent_blocks(final_text or "").strip() and visible:
            _, final_text = visible.pop()
        for message_id, text in visible:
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
            self._persist_emitted_assistant_messages(session_id, emitted_message_ids)
        return final_text

    def _persist_emitted_assistant_messages(
        self, session_id: str, emitted_message_ids: set[str]
    ) -> None:
        """Record delivered assistant messages so a restored poll skips them."""

        update_active_poll = getattr(
            getattr(self._agent, "sessions", None), "update_active_poll_state", None
        )
        if callable(update_active_poll):
            update_active_poll(
                session_id, emitted_assistant_messages=sorted(emitted_message_ids)
            )

    async def run_prompt_poll(
        self,
        request: AgentRequest,
        server: OpenCodeGeneration,
        session_id: str,
        *,
        model_dict: Optional[Dict[str, str]],
        reasoning_effort: Optional[str],
        baseline_message_ids: set[str],
    ) -> tuple[Optional[str], bool]:
        """Poll messages for a prompt.

        Returns:
            (final_text, should_emit_final_result)

        If `should_emit_final_result` is False, the caller should exit without
        emitting a final result message.
        """

        seen_tool_calls: set[str] = set()
        emitted_assistant_messages: set[str] = set()
        final_text: Optional[str] = None
        poll_failures = 0

        def _relative_path(path: str) -> str:
            return self._agent._to_relative_path(path, request.working_path)

        poll_iter = 0
        last_checkpoint_id: Optional[str] = None
        while True:
            poll_iter += 1
            try:
                messages = await list_session_messages(
                    server,
                    session_id,
                    request.working_path,
                    stop_at_ids=baseline_message_ids or None,
                )
                poll_failures = 0
                last_checkpoint_id = await self._observe_native_continuity_evidence(
                    agent_session_id=self._poll_agent_session_id(request),
                    native_session_id=session_id,
                    server=server,
                    messages=messages,
                    baseline_message_ids=baseline_message_ids,
                    last_recorded_id=last_checkpoint_id,
                )
                if poll_iter % 5 == 0:
                    last_info = messages[-1].get("info", {}) if messages else {}
                    logger.info(
                        "OpenCode poll heartbeat %s iter=%s last=%s role=%s completed=%s finish=%s error=%s",
                        session_id,
                        poll_iter,
                        last_info.get("id"),
                        last_info.get("role"),
                        bool(last_info.get("time", {}).get("completed")),
                        last_info.get("finish"),
                        bool(last_info.get("error")),
                    )
            except asyncio.TimeoutError:
                poll_failures += 1
                if poll_failures >= _POLL_FAILURE_SETTLE_LIMIT:
                    await self._settle_poll_transport_failure(
                        request=request,
                        server=server,
                        session_id=session_id,
                        working_path=request.working_path,
                        failures=poll_failures,
                    )
                    return None, False
                logger.warning("Timed out polling OpenCode messages")
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                continue
            except Exception as poll_err:
                poll_failures += 1
                if poll_failures >= _POLL_FAILURE_SETTLE_LIMIT:
                    await self._settle_poll_transport_failure(
                        request=request,
                        server=server,
                        session_id=session_id,
                        working_path=request.working_path,
                        failures=poll_failures,
                    )
                    return None, False
                logger.warning(f"Failed to poll OpenCode messages: {poll_err}")
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                continue

            for message in messages:
                info = message.get("info", {})
                message_id = info.get("id")
                if not message_id or message_id in baseline_message_ids:
                    continue
                if info.get("role") != "assistant":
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
                        message = self._t("error.opencodeQuestionToolDisabled")
                        logger.warning("Aborting OpenCode session %s after disabled question tool call", session_id)
                        # Terminal abort → error RESULT so the outbound chokepoint
                        # turns the dot red (not a bare notify that never settles it).
                        await emit_output(
                            self._agent.controller,
                            request.context,
                            TurnEnd(outcome=TurnOutcome.FAILED, text=message, output=terminal_output_for(request)),
                        )
                        try:
                            await server.abort_session(session_id, request.working_path)
                        except Exception as abort_err:
                            logger.warning("Failed to abort disabled question session %s: %s", session_id, abort_err)
                        return None, False

                    toolcall = self._agent._get_formatter(request.context).format_toolcall(
                        tool_name,
                        tool_input,
                        get_relative_path=_relative_path,
                    )
                    await emit_output(self._agent.controller, request.context, ToolActivity(toolcall))
                    seen_tool_calls.add(call_key)

                if (
                    info.get("time", {}).get("completed")
                    and message_id not in emitted_assistant_messages
                    and info.get("finish") == "tool-calls"
                ):
                    text = self._agent._extract_response_text(message)
                    if text:
                        await emit_output(self._agent.controller, request.context, Narration(text))
                    emitted_assistant_messages.add(message_id)
                    self._persist_emitted_assistant_messages(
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
                        request.working_path,
                    )
                last_message = _settlement_assistant_message(
                    messages,
                    baseline_message_ids,
                    native_live=native_live,
                    awaiting_after_ids=awaiting_after_ids,
                )
                last_info = _message_info(last_message) if last_message else {}
                last_id = last_info.get("id")

                if (
                    last_message is not None
                    and last_id
                    and last_info.get("time", {}).get("completed")
                ):
                    msg_error = last_info.get("error")
                    if msg_error:
                        diagnostic = _opencode_error_text(msg_error)
                        hub_recovery_ended = _is_model_hub_recovery_exhausted(request.context, msg_error)

                        logger.warning(
                            "OpenCode message error detected for %s: %s",
                            session_id,
                            diagnostic[:200],
                        )

                        await self._record_model_hub_failure(request.context, diagnostic)
                        message = (
                            self._t("modelHub.recovery.ended")
                            if hub_recovery_ended
                            else self._t("error.opencodeBackendError", error=diagnostic)
                        )
                        await emit_backend_failure(
                            self._agent.controller,
                            request.context,
                            "opencode",
                            diagnostic,
                            display_text=message,
                            request=request,
                            failure_id=str(last_id or ""),
                        )
                        # Terminal: stop polling AND signal the caller NOT to emit the
                        # "(No response from OpenCode)" warning result — that warning is
                        # idle and would reset the dot we (or the auth-recovery path)
                        # just settled to failed. Mirrors the question-tool abort's
                        # ``return None, False`` rather than ``break`` (→ should_emit
                        # True → the idle warning) (Codex P2).
                        return None, False

                    if last_info.get("finish") != "tool-calls":
                        final_text = await self._settle_final_text(
                            request.context,
                            session_id,
                            messages,
                            baseline_message_ids,
                            last_message,
                            emitted_assistant_messages,
                        )
                        if not final_text and not msg_error:
                            logger.warning(
                                "Last message %s has no text parts (finish=%s); "
                                "searching earlier messages for response text",
                                last_id,
                                last_info.get("finish"),
                            )
                            final_text = self._fallback_extract_text(
                                messages,
                                baseline_message_ids,
                                last_message_id=last_id,
                                emitted_message_ids=emitted_assistant_messages,
                            )
                        if not final_text and not msg_error and is_empty_terminal_opencode_message(last_message):
                            logger.warning(
                                "OpenCode session %s completed without text/error (provider=%s model=%s variant=%s)",
                                session_id,
                                (model_dict or {}).get("providerID"),
                                (model_dict or {}).get("modelID"),
                                reasoning_effort,
                            )
                            break
                        break

            await asyncio.sleep(_POLL_INTERVAL_SECONDS)

        return final_text, True

    async def run_restored_poll_loop(self, poll_info, server: OpenCodeGeneration) -> bool:
        """Continue a poll loop that was interrupted by restart, on its own generation."""

        session_id = poll_info.opencode_session_id
        restored_request = self._build_restored_ack_request(poll_info)
        context = restored_request.context
        processing_snapshot = (
            poll_info.processing_indicator if isinstance(poll_info.processing_indicator, dict) else {}
        )
        bind_persisted_launch(context, processing_snapshot.get("model_hub_launch"))

        await emit_output(
            self._agent.controller, context, Notice("Resuming interrupted OpenCode session after restart...")
        )

        baseline_message_ids = set(poll_info.baseline_message_ids)
        seen_tool_calls = set(poll_info.seen_tool_calls)
        emitted_assistant_messages = set(poll_info.emitted_assistant_messages)
        final_text: Optional[str] = None

        started_at = time.monotonic()

        def _relative_path(path: str) -> str:
            return self._agent._to_relative_path(path, poll_info.working_path)

        try:
            poll_iter = 0
            poll_failures = 0
            last_checkpoint_id: Optional[str] = None
            while True:
                poll_iter += 1
                try:
                    messages = await list_session_messages(
                        server,
                        session_id,
                        poll_info.working_path,
                        stop_at_ids=baseline_message_ids or None,
                    )
                    poll_failures = 0
                    last_checkpoint_id = await self._observe_native_continuity_evidence(
                        agent_session_id=restored_agent_session_id_from_poll_info(poll_info),
                        native_session_id=session_id,
                        server=server,
                        messages=messages,
                        baseline_message_ids=baseline_message_ids,
                        last_recorded_id=last_checkpoint_id,
                    )
                    if poll_iter % 5 == 0:
                        last_info = messages[-1].get("info", {}) if messages else {}
                        logger.info(
                            "OpenCode restored poll heartbeat %s iter=%s last=%s role=%s completed=%s finish=%s error=%s",
                            session_id,
                            poll_iter,
                            last_info.get("id"),
                            last_info.get("role"),
                            bool(last_info.get("time", {}).get("completed")),
                            last_info.get("finish"),
                            bool(last_info.get("error")),
                        )
                except asyncio.TimeoutError:
                    poll_failures += 1
                    if poll_failures >= _POLL_FAILURE_SETTLE_LIMIT:
                        await self._settle_poll_transport_failure(
                            request=restored_request,
                            server=server,
                            session_id=session_id,
                            working_path=poll_info.working_path,
                            failures=poll_failures,
                        )
                        await self.remove_restored_ack(poll_info)
                        return True
                    logger.warning("Timed out polling restored OpenCode messages")
                    await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                    continue
                except Exception as poll_err:
                    poll_failures += 1
                    if poll_failures >= _POLL_FAILURE_SETTLE_LIMIT:
                        await self._settle_poll_transport_failure(
                            request=restored_request,
                            server=server,
                            session_id=session_id,
                            working_path=poll_info.working_path,
                            failures=poll_failures,
                        )
                        await self.remove_restored_ack(poll_info)
                        return True
                    logger.warning(f"Failed to poll OpenCode messages (restored): {poll_err}")
                    await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                    continue

                for message in messages:
                    info = message.get("info", {})
                    message_id = info.get("id")
                    if not message_id or message_id in baseline_message_ids:
                        continue
                    if info.get("role") != "assistant":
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
                            message = self._t("error.opencodeQuestionToolDisabledRestored")
                            logger.warning(
                                "Aborting restored OpenCode session %s after disabled question tool call",
                                session_id,
                            )
                            # Terminal abort → error RESULT (settles the dot red).
                            await emit_output(
                                self._agent.controller,
                                context,
                                TurnEnd(outcome=TurnOutcome.FAILED, text=message, output=terminal_turn_output()),
                            )
                            try:
                                await server.abort_session(session_id, poll_info.working_path)
                            except Exception as abort_err:
                                logger.warning("Failed to abort disabled question session %s: %s", session_id, abort_err)
                            await self.remove_restored_ack(poll_info)
                            return True

                        seen_tool_calls.add(call_key)

                        poll_info.seen_tool_calls = list(seen_tool_calls)
                        self._agent.sessions.update_active_poll_state(
                            session_id, seen_tool_calls=poll_info.seen_tool_calls
                        )

                        if tool_name in (
                            "read",
                            "write",
                            "edit",
                            "bash",
                            "shell",
                            "glob",
                            "grep",
                        ):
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

                    if (
                        info.get("time", {}).get("completed")
                        and message_id not in emitted_assistant_messages
                        and info.get("finish") == "tool-calls"
                    ):
                        text = self._agent._extract_response_text(message)
                        if text:
                            await emit_output(self._agent.controller, context, Narration(text))
                        emitted_assistant_messages.add(message_id)
                        poll_info.emitted_assistant_messages = sorted(emitted_assistant_messages)
                        self._persist_emitted_assistant_messages(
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
                            poll_info.working_path,
                        )
                    last_message = _settlement_assistant_message(
                        messages,
                        baseline_message_ids,
                        native_live=native_live,
                        awaiting_after_ids=awaiting_after_ids,
                    )
                    last_info = _message_info(last_message) if last_message else {}
                    if last_info.get("id"):
                        time_info = last_info.get("time") or {}
                        if time_info.get("completed"):
                            msg_error = last_info.get("error")
                            if msg_error:
                                error_text = _opencode_error_text(msg_error)
                                hub_recovery_ended = _is_model_hub_recovery_exhausted(context, msg_error)
                                await self._record_model_hub_failure(context, error_text)
                                message = (
                                    self._t("modelHub.recovery.ended")
                                    if hub_recovery_ended
                                    else self._t("error.opencodeBackendError", error=error_text)
                                )
                                await emit_backend_failure(
                                    self._agent.controller,
                                    context,
                                    "opencode",
                                    error_text,
                                    display_text=message,
                                    request=restored_request,
                                    failure_id=str(last_info.get("id") or ""),
                                )
                                await self.remove_restored_ack(poll_info)
                                return True

                            if last_info.get("finish") != "tool-calls":
                                final_text = await self._settle_final_text(
                                    context,
                                    session_id,
                                    messages,
                                    baseline_message_ids,
                                    last_message,
                                    emitted_assistant_messages,
                                )
                                if not final_text and not msg_error:
                                    logger.warning(
                                        "Restored poll: last message %s has no text parts (finish=%s); "
                                        "searching earlier messages for response text",
                                        last_info.get("id"),
                                        last_info.get("finish"),
                                    )
                                    final_text = self._fallback_extract_text(
                                        messages,
                                        baseline_message_ids,
                                        last_message_id=last_info.get("id"),
                                        emitted_message_ids=emitted_assistant_messages,
                                    )
                                if not final_text and not msg_error and is_empty_terminal_opencode_message(last_message):
                                    logger.warning(
                                        "Restored OpenCode session %s completed without text/error",
                                        session_id,
                                    )
                                    break
                                break

                await asyncio.sleep(_POLL_INTERVAL_SECONDS)

            if final_text:
                await self._agent.emit_result_message(
                    context,
                    final_text,
                    subtype="success",
                    started_at=started_at,
                    parse_mode="markdown",
                )
            else:
                await self._agent.emit_result_message(
                    context,
                    "(No response from OpenCode)",
                    subtype="warning",
                    started_at=started_at,
                )

            # Clean up ack reaction after result is sent
            await self.remove_restored_ack(poll_info)
            return True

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

    async def settle_restored_readonly_completed(
        self,
        poll_info,
        server: OpenCodeGeneration,
        messages: list[Dict[str, Any]],
    ) -> bool:
        """Deliver an offline-completed turn once from read-only snapshot evidence."""

        session_id = poll_info.opencode_session_id
        restored_request = self._build_restored_ack_request(poll_info)
        context = restored_request.context
        processing_snapshot = (
            poll_info.processing_indicator if isinstance(poll_info.processing_indicator, dict) else {}
        )
        bind_persisted_launch(context, processing_snapshot.get("model_hub_launch"))

        baseline_message_ids = set(poll_info.baseline_message_ids)
        emitted_assistant_messages = set(poll_info.emitted_assistant_messages)
        started_at = time.monotonic()

        await self._observe_native_continuity_evidence(
            agent_session_id=restored_agent_session_id_from_poll_info(poll_info),
            native_session_id=session_id,
            server=server,
            messages=messages,
            baseline_message_ids=baseline_message_ids,
            last_recorded_id=None,
        )

        last_message = _settlement_assistant_message(
            messages,
            baseline_message_ids,
            native_live=False,
        )
        last_info = _message_info(last_message) if last_message else {}
        msg_error = last_info.get("error")
        if msg_error:
            error_text = _opencode_error_text(msg_error)
            hub_recovery_ended = _is_model_hub_recovery_exhausted(context, msg_error)
            await self._record_model_hub_failure(context, error_text)
            message = (
                self._t("modelHub.recovery.ended")
                if hub_recovery_ended
                else self._t("error.opencodeBackendError", error=error_text)
            )
            await emit_backend_failure(
                self._agent.controller,
                context,
                "opencode",
                error_text,
                display_text=message,
                request=restored_request,
                failure_id=str(last_info.get("id") or session_id),
            )
            await self.remove_restored_ack(poll_info)
            return True

        final_text = await self._settle_final_text(
            context,
            session_id,
            messages,
            baseline_message_ids,
            last_message,
            emitted_assistant_messages,
        )
        if not final_text and last_info.get("id"):
            final_text = self._fallback_extract_text(
                messages,
                baseline_message_ids,
                last_message_id=last_info.get("id"),
                emitted_message_ids=emitted_assistant_messages,
            )

        if final_text:
            await self._agent.emit_result_message(
                context,
                final_text,
                subtype="success",
                started_at=started_at,
                parse_mode="markdown",
            )
        else:
            await self._agent.emit_result_message(
                context,
                "(No response from OpenCode)",
                subtype="warning",
                started_at=started_at,
            )

        await self.remove_restored_ack(poll_info)
        return True

    async def settle_restored_readonly_interrupted(
        self,
        poll_info,
        server: OpenCodeGeneration,
        messages: list[Dict[str, Any]],
        *,
        error_text: str,
        display_text: str,
    ) -> bool:
        """Settle an interrupted turn from read-only snapshot evidence without replaying."""

        session_id = poll_info.opencode_session_id
        restored_request = self._build_restored_ack_request(poll_info)
        context = restored_request.context
        processing_snapshot = (
            poll_info.processing_indicator if isinstance(poll_info.processing_indicator, dict) else {}
        )
        bind_persisted_launch(context, processing_snapshot.get("model_hub_launch"))

        baseline_message_ids = set(poll_info.baseline_message_ids)
        await self._observe_native_continuity_evidence(
            agent_session_id=restored_agent_session_id_from_poll_info(poll_info),
            native_session_id=session_id,
            server=server,
            messages=messages,
            baseline_message_ids=baseline_message_ids,
            last_recorded_id=None,
        )

        steering_snapshot = processing_snapshot.get("opencode_native_steering")
        logical_turn_id = (
            str(steering_snapshot.get("logical_turn_id") or "").strip()
            if isinstance(steering_snapshot, dict)
            else ""
        )
        start_attempt_id = str(processing_snapshot.get("delivery_start_attempt_id") or "").strip()
        lost_generation_id = str(processing_snapshot.get("opencode_generation_id") or "").strip()
        scope_id = logical_turn_id or start_attempt_id or lost_generation_id
        failure_id = (
            f"lost-generation:{session_id}:{scope_id}"
            if scope_id
            else f"lost-generation:{session_id}"
        )

        await emit_backend_failure(
            self._agent.controller,
            context,
            "opencode",
            error_text,
            display_text=display_text,
            request=restored_request,
            failure_id=failure_id,
        )
        await self.remove_restored_ack(poll_info)
        return True
