"""Evidence for omitting a refused input, never a rewrite of transcript content."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Sequence

from core.agent_core.harness.store import ContextEntry
from core.agent_core.messages import (
    AssistantMessage, RefusalNotice, RefusalRecovery, TextBlock, ThinkingBlock, UserMessage, has_reply, text,
)
from core.agent_input import im_name
from core.input_source import IM_PLATFORMS


RESULT = "[A result was left out here: the provider refused to answer it.]"


def silent_refusal(message: AssistantMessage) -> bool:
    return message.stop_reason == "refusal" and all(
        isinstance(block, ThinkingBlock) or isinstance(block, TextBlock) and not block.text.strip()
        for block in message.content
    )


def answered(message: AssistantMessage) -> bool:
    return message.stop_reason in {"stop", "tool_use", "length"} and (bool(message.tool_calls) or has_reply(message))


@dataclass(frozen=True)
class RefusedHistory:
    omitted: frozenset[str]
    # Legacy decisions are tentative until a response commits the actual omission.
    legacy: tuple[str, ...]
    pending: tuple[ContextEntry, ...]


def history(rows: Sequence[ContextEntry]) -> RefusedHistory:
    """Rows in commit order, not rendered order (a result can arrive late).

    Never infer an omission before the last real answer. On an old release that
    answer saw the original. On a new one its metadata binds the exception.
    """
    bound: set[str] = set()
    pending: list[ContextEntry] = []
    legacy_end = 0
    for row in rows:
        if row.kind in ("input", "tool_result"):
            if row.payload.get("saved_input", {}).get("refusal_omitted") == row.row_id:
                bound.add(row.row_id)
            pending.append(row)
        elif row.kind == "response":
            message = row.message
            if message.refusal_omitted:
                bound.update(message.refusal_omitted)
            if answered(message):
                pending.clear()
                legacy_end = 0
            elif message.refusal_omitted is None and silent_refusal(message):
                legacy_end = len(pending)
    legacy = tuple(row.row_id for row in pending[:legacy_end] if row.row_id not in bound)
    bound.update(legacy)
    return RefusedHistory(frozenset(bound), legacy, tuple(row for row in pending[legacy_end:] if row.row_id not in bound))


def _origin(row: ContextEntry) -> Mapping:
    return row.payload.get("im_origin", {})


def _sender(row: ContextEntry) -> str:
    origin = _origin(row)
    return im_name(origin.get("sender_name")) or im_name(origin.get("sender_id"))


def _own(row: ContextEntry) -> bool:
    if row.kind != "input":
        return False
    origin = _origin(row)
    if origin:
        return origin.get("role") == "admin"
    return row.payload.get("saved_input", {}).get("type", row.payload.get("input_type", "user")) == "user"


def _platform(row: ContextEntry) -> str | None:
    name = _origin(row).get("platform")
    return name if isinstance(name, str) and name in IM_PLATFORMS else None


def omitted_message(row: ContextEntry) -> UserMessage:
    origin = _origin(row)
    who = _sender(row)
    room = im_name(origin.get("room"))
    name = im_name(origin.get("channel_name"))
    number = origin.get("number")
    source = ""
    if who and room and type(number) is int and number > 0 and row.created_at is not None:
        when = datetime.fromtimestamp(row.created_at, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
        place = f' in "{name}"' if name else ""
        source = f" from {who}{place} ({room}/{number}, {when})"
    marker = text(f"[A message{source} was left out here: the provider refused to answer it.]")
    # The input body is a single block, followed only by attachments. Do not
    # trust a matching prefix inside that body, even on a multi-part input.
    blocks = row.message.content
    last = next((i for i in reversed(range(len(blocks))) if isinstance(blocks[i], TextBlock)), 0)
    index = 0
    for tag in ("environment", "instructions_notice", "fork"):
        if index < last and isinstance(blocks[index], TextBlock):
            value = blocks[index].text
            if value.startswith(f"<{tag}>\n") and value.endswith(f"</{tag}>"):
                index += 1
    return UserMessage((*blocks[:index], marker))


@dataclass(frozen=True)
class Repair:
    omitted: tuple[str, ...]
    personal: tuple[str, ...]
    notice: RefusalNotice | None

    def decision(self, turn_id: str) -> RefusalRecovery:
        return RefusalRecovery(turn_id, self.personal, self.notice.message_id if self.notice else None,
                               self.notice.who if self.notice else None)


def resume(rows: Sequence[ContextEntry], session_id: str, turn_id: str) -> tuple[Repair | None, bool]:
    """The decision spends this Turn's allowance. Its first successor ends the recovery phase."""
    successor = False
    for row in reversed(rows):
        if row.kind != "response" or row.session_id != session_id:
            continue
        decision = row.message.refusal_recovery
        if decision is not None:
            if decision.turn_id != turn_id:
                break
            if successor:
                return None, True
            notice = (RefusalNotice(row.message.origin.provider, decision.platform, decision.notice_id)
                      if decision.notice_id else None)
            return Repair(row.message.refusal_omitted, decision.personal, notice), True
        successor = True
    return None, False


def repair(rows: Sequence[ContextEntry], visible: set[str], provider: str) -> Repair | None:
    pending = [row for row in history(rows).pending if row.row_id in visible]
    if not pending:
        return None
    own = tuple(row.row_id for row in pending if _own(row))
    others = [row for row in pending if not _own(row)]
    if not others:
        return Repair(own, (), RefusalNotice(provider, _platform(pending[0]), own[0]))
    notice = next((RefusalNotice(provider, platform, row.row_id) for row in others
                   if (platform := _platform(row))), None)
    return Repair(tuple(row.row_id for row in others), own, notice)
