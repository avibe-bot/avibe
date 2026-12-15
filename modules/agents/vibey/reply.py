"""Send only to an explicitly addressed IM room; never emit a Turn output."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import json
from typing import Any

from sqlalchemy.engine import Engine

from core.agent_core.messages import text
from core.agent_core.tools.base import ToolContext, ToolResult, ToolSpec
from core.im_input import _NATIVE_ID
from core.im_reply import Refused, claim, destination, parse_room
from core.reply_enhancer import process_reply


def _result(receipt: dict) -> ToolResult:
    return ToolResult((text(json.dumps(receipt, ensure_ascii=False)),), is_error=not receipt["ok"])


class ReplyTool:
    spec = ToolSpec(
        "reply",
        "Send text to a room bound to you, with `room` (thread included) and `reply_to` (message id) only as in an IM line "
        "from that room. Never to acknowledge. If `uncertain`, the text may have arrived: do not resend blindly.",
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
            return _result({"ok": False, "code": "bot_unavailable"})
        previous = await asyncio.to_thread(claim, self.engine, call)
        if previous:
            return _result(previous)
        sent = []
        try:
            receipt = await self._send(arguments, ctx, sent)
        except Refused as exc:
            receipt = {"ok": False, "code": str(exc)}
            if str(exc) in {"unknown_thread", "unknown_reply_to"}:
                receipt["reason"] = "That thread or message is not known in this room; use ids from an IM line of the room."
        except (asyncio.TimeoutError, ConnectionError):
            receipt = {"ok": False, "code": "uncertain"}
        except Exception as exc:
            # Do not expose request URLs, headers or entire SDK responses.
            response = getattr(exc, "response", None)
            reason = response.get("error") if hasattr(response, "get") else None
            if not reason and isinstance(exc, (RuntimeError, ValueError)):
                reason = str(exc).splitlines()[0][:300] if str(exc) else None
            receipt = {"ok": False, "code": "failed", "reason": reason or getattr(exc, "text", None) or type(exc).__name__}
        if sent and not receipt["ok"]:
            receipt.update(message_id=sent[0], parts_sent=len(sent))
        await asyncio.to_thread(claim, self.engine, call, receipt)
        return _result(receipt)

    async def _send(self, arguments: Mapping[str, Any], ctx: ToolContext, sent: list[str]) -> dict:
        room = parse_room(arguments.get("room", ""))
        body = arguments.get("text", "").strip()
        reply_to = arguments.get("reply_to")
        if reply_to is not None and not _NATIVE_ID.fullmatch(reply_to):
            raise Refused("unknown_reply_to")
        parsed = process_reply("\n" + body)
        if not body or parsed.files or parsed.buttons or parsed.secret_requests or parsed.visible_text.strip() != body:
            raise Refused("unsupported")
        platform = room.platform
        applied = platform not in {"discord", "wechat"}
        target = await asyncio.to_thread(destination, self.engine, self.session_id, room, reply_to)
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
            mid = await client.send_message(target, chunk, parse_mode="markdown", reply_to=reply_to if applied else None)
            if not mid:
                raise Refused("uncertain")
            sent.append(str(mid))
        receipt = {"ok": True, "room": room.to_key(), "message_id": sent[0]}
        if len(sent) > 1:
            receipt["parts"] = len(sent)
        if reply_to:
            receipt["reply_to_applied"] = applied
        if platform == "wechat" and sent[0].startswith("wc-"):
            receipt["message_id_native"] = False
        return receipt
