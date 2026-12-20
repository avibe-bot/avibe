"""One read-only side question. There is no Agent, tool registry, transcript or retry loop here."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from core.agent_core.messages import AssistantMessage, TextBlock, ToolResultMessage, UserMessage


@dataclass(frozen=True)
class Question:
    text: str
    validate: Callable[[str], Any]
    refusal: str


@dataclass(frozen=True)
class Guards:
    admit: Callable[[], Awaitable[None]] | None = None
    lock_prefix: bool = False
    cut_hosted: bool = False
    disable_tools: bool = False


class Rejected(Exception):
    """Only a bounded reason code, never provider output or a request."""


async def ask(question: Question, send: Callable[[tuple, Guards], Awaitable[AssistantMessage]],
              guards: Guards = Guards(), *, usage_out: dict[str, int] | None = None) -> tuple[Any, dict]:
    """Expose metering before validation so rejection or cancellation cannot discard a paid response."""
    tail = (UserMessage((TextBlock(question.text),)),)
    usage = dict(input_tokens=0, cache_read_tokens=0, cache_write_tokens=0, output_tokens=0)
    if guards.admit:
        await guards.admit()
    for _ in range(2):
        answer = await send(tail, guards)
        if answer.usage:
            for key in usage:
                usage[key] += getattr(answer.usage, key)
            if usage_out is not None:
                usage_out.update(usage)
        if not answer.tool_calls:
            if answer.stop_reason != 'stop':
                raise Rejected('model', 'interrupted')
            text = ''.join(block.text for block in answer.content if isinstance(block, TextBlock))
            return question.validate(text), usage
        # Even calls on the second response get paired errors, but never a third send.
        tail += (answer, *(ToolResultMessage(call.id, call.name, (TextBlock(question.refusal),), is_error=True)
                            for call in answer.tool_calls))
    raise Rejected('tools')
