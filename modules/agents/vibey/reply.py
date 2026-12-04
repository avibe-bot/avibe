"""A Bot's reply tool. The call's result is a receipt, never a second copy of its text."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from core.agent_core.messages import text
from core.agent_core.tools.base import CallInstance, ToolContext, ToolResult, ToolSpec
from core.agent_output import Reply
from core.message_output import MessageOutput


def reply_key(call: CallInstance) -> str:
    # Response row ids are generated locally; a provider call id alone can recur.
    return f"reply:{call.response_id}:{call.tool_call_id}"


def sent_result() -> ToolResult:
    return ToolResult((text("Reply sent."),), details={"reply_sent": True})


class ReplyTool:
    spec = ToolSpec(
        "reply",
        "Send the user a message in the middle of your work and keep working. Use it only when you have something "
        "that helps them: the answer they asked for, or news that changes what they will do. Not to acknowledge, "
        "not to describe what you are doing. It is not your final reply: end the Turn as you otherwise would, "
        "leaving out what you already said here.",
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"], "additionalProperties": False},
    )

    def __init__(self, send: Callable[[CallInstance, Reply], Awaitable[bool]]) -> None:
        self._send = send

    async def execute(self, arguments: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        body = arguments.get("text")
        if ctx.call is None or not isinstance(body, str):
            return ToolResult((text("No reply sent."),), is_error=True)
        output = MessageOutput(completes_run=False, idempotency_key=reply_key(ctx.call), durable_call_reply=True)
        if await self._send(ctx.call, Reply(body, output=output)):
            return sent_result()
        return ToolResult((text("No reply sent."),))
