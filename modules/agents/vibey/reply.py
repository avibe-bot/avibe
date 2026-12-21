"""Send only to an explicitly addressed IM room; never emit a Turn output."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
import json
import logging
import re
from typing import Any

from sqlalchemy.engine import Engine

from core.agent_core.messages import text
from core.agent_core.tools.base import ToolContext, ToolResult, ToolSpec
from core.im_input import _NATIVE_ID
from core.im_reply import Refused, claim, destination, parse_room
from core.message_mirror import persist_agent_message
from core.message_output import DEFAULT_RESULT_MAX_CHARS
from core.reply_enhancer import process_reply, strip_silent_blocks
from modules.im.base import MessageContext, RoomNotBound, SendRejected

logger = logging.getLogger(__name__)


def _failure(exc: Exception) -> dict:
    # Only a definite rejection allows the model to consider sending again.
    # Never echo SDK exceptions containing request URLs or headers.
    if isinstance(exc, RoomNotBound):
        return {"ok": False, "code": "not_bound"}
    response = getattr(exc, "response", None)
    status = getattr(exc, "status", None) or getattr(response, "status_code", None)
    if isinstance(exc, SendRejected):
        reason = str(exc)
    elif isinstance(status, int) and 400 <= status < 500:
        detail = response.get("error") if hasattr(response, "get") else None
        reason = detail or getattr(exc, "text", None) or getattr(exc, "message", None) or f"HTTP {status}"
    elif status == 200 and hasattr(response, "get") and response.get("error"):
        reason = response.get("error")  # Slack API rejection in a successful HTTP envelope.
    else:
        return {"ok": False, "code": "uncertain"}
    return {"ok": False, "code": "failed", "reason": str(reason)[:300]}


def _without_broadcast(platform: str, body: str) -> str:
    if platform == "lark":
        return re.sub(r'''<(?=at\s+[^>]*?\bid\s*=\s*['"]?all\b)''', "＜", body, flags=re.I)
    return body


def receipt_result(receipt: dict) -> ToolResult:
    return ToolResult((text(json.dumps(receipt, ensure_ascii=False)),), is_error=not receipt["ok"])


class ReplyTool:
    spec = ToolSpec(
        "reply",
        "Send plain text into a room bound to you: `room` is an IM line's `room=` verbatim (thread included), "
        "`reply_to` its `message=` id; never invent either. Not for acknowledging. After `uncertain`, or `failed` with "
        "`parts_sent`, some text may have arrived: do not resend. After `not_bound`, `unknown_thread`, "
        "`unknown_reply_to` or `invalid_room`, do not guess another address.",
        {"type": "object", "properties": {key: {"type": "string"} for key in ("room", "text", "reply_to")},
         "required": ["room", "text"], "additionalProperties": False},
    )

    def __init__(self, controller, engine: Engine, session_id: str, live: Callable[[], bool]) -> None:
        self.controller = controller
        self.engine = engine
        self.session_id = session_id
        self.live = live

    async def execute(self, arguments: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        call = ctx.call
        if not call or call.session_id != self.session_id or not self.live() or ctx.cancel.cancelled:
            return receipt_result({"ok": False, "code": "bot_unavailable"})
        previous = await asyncio.to_thread(claim, self.engine, call)
        if previous:
            return receipt_result(previous)
        sent = []
        try:
            receipt = await self._send(arguments, ctx, sent)
            if receipt["room"].startswith("avibe::channel::") or '_envelope' in receipt:
                from core.inbox_events import bus

                envelope = receipt.pop('_envelope', None)
                failure = await asyncio.to_thread(
                    claim, self.engine, call, receipt, reply_to=arguments.get('reply_to'), room_envelope=envelope,
                    room_text=arguments['text'].strip(),
                )
                if failure:
                    return receipt_result(failure)
                if 'message_id' not in receipt or receipt['room'].startswith('avibe::channel::top_'):
                    return receipt_result(receipt)  # Silent close or topic (claim published its own hint).
                try:
                    bus.publish("room.message", {"room": receipt["room"], "message_id": receipt["message_id"], "direction": "out"})
                except Exception:
                    pass  # Never overwrite a committed send if its refetch hint was lost.
                return receipt_result(receipt)
        except Refused as exc:
            receipt = {"ok": False, "code": str(exc)}
            if str(exc) in {"unknown_thread", "unknown_reply_to"}:
                receipt["reason"] = "That thread or message is not known in this room; use ids from an IM line of the room."
        except Exception as exc:
            receipt = _failure(exc)
        if sent and not receipt["ok"]:
            receipt.update(message_id=sent[0], parts_sent=len(sent))
        await asyncio.to_thread(claim, self.engine, call, receipt)
        return receipt_result(receipt)

    async def _persist_envelope(self, context: MessageContext, body: str, envelope: dict[str, str],
                                native_message_id: str | None = None) -> None:
        spec = {**(context.platform_specific or {}), "agent_session_id": self.session_id, "suppress_delivery": True}
        context = replace(context, platform_specific=spec)
        try:
            await asyncio.to_thread(
                persist_agent_message,
                context,
                "assistant",
                body,
                envelope=envelope,
                metadata={'reply_tool_envelope': True},
                native_message_id=native_message_id,
            )
        except Exception:
            # The native send is already committed at this point. Keep its receipt
            # truthful and leave the normal mirror retry/repair path to reconcile it.
            logger.warning("reply-tool envelope mirror failed", exc_info=True)

    async def _send(self, arguments: Mapping[str, Any], ctx: ToolContext, sent: list[str]) -> dict:
        room = parse_room(arguments.get("room", ""))
        body = arguments["text"].strip() if isinstance(arguments.get("text"), str) else ""
        reply_to = arguments.get("reply_to")
        if "reply_to" in arguments and (not isinstance(reply_to, str) or not _NATIVE_ID.fullmatch(reply_to)):
            raise Refused("unknown_reply_to")
        if not body or strip_silent_blocks(body) != body:
            raise Refused("unsupported")
        parsed = process_reply("\n" + body)
        if parsed.files or parsed.buttons or parsed.secret_requests:
            raise Refused("unsupported")
        if parsed.envelope:
            body = parsed.text.strip()
            if not body and (parsed.envelope.get('subject') or not parsed.envelope.get('closes')):
                raise Refused("unsupported")
        elif parsed.visible_text.strip() != body:
            raise Refused("unsupported")
        platform = room.platform
        # A silent close has no native I/O. Authorize and apply it in the same
        # transaction as its call receipt, just like an Avibe room send.
        if platform == "avibe" or (parsed.envelope and not body):
            if len(body) > DEFAULT_RESULT_MAX_CHARS:
                raise Refused("failed")
            if ctx.cancel.cancelled or not self.live():
                raise Refused("bot_unavailable")
            receipt = {"ok": True, "room": room.to_key(), "reply_to_applied": bool(reply_to and body)}
            if parsed.envelope:
                receipt['_envelope'] = (body, parsed.envelope)
            return receipt
        body = _without_broadcast(platform, body)
        target = await asyncio.to_thread(destination, self.engine, self.session_id, room, reply_to)
        # Validate the requested message above, but send and report the same native
        # parent. Slack and Lark address the thread root, not a nested reply.
        threaded = platform in {"slack", "lark"}
        if threaded:
            parent = target.thread_id or reply_to
        elif platform == "telegram":
            parent = reply_to
        else:
            parent = None
        client = self.controller.im_clients.get(platform)
        if not client or not self.controller.is_im_transport_ready(platform):
            raise Refused("platform_unavailable")
        if platform == "wechat":
            body = await asyncio.to_thread(client.format_markdown, body)
        splitter = self.controller.message_dispatcher.split_room_reply
        chunks = await asyncio.to_thread(splitter, target, body)
        for chunk in chunks:
            current = await asyncio.to_thread(destination, self.engine, self.session_id, room, reply_to)
            if current.channel_id != target.channel_id:
                raise Refused("not_bound")
            if ctx.cancel.cancelled or not self.live():
                raise Refused("bot_unavailable")
            if self.controller.im_clients.get(platform) is not client or not self.controller.is_im_transport_ready(platform):
                raise Refused("platform_unavailable")
            mid = await client.send_message(target, chunk, parse_mode="markdown", reply_to=parent)
            if not mid:
                raise Refused("uncertain")
            sent.append(str(mid))
        receipt = {"ok": True, "room": room.to_key(), "message_id": sent[0]}
        if parsed.envelope:
            await self._persist_envelope(target, body, parsed.envelope, sent[0])
        if len(sent) > 1:
            receipt["parts"] = len(sent)
        if reply_to:
            receipt["reply_to_applied"] = parent == reply_to
            if threaded:
                receipt["threaded"] = True
        if platform == "wechat" and sent[0].startswith("wc-"):
            receipt["message_id_native"] = False
        return receipt
