"""The durable part of a checkpoint. No model requests, parent IDs or credentials.

The Session writer owns the journal. The conversation is already durable: retain a
fingerprint of what the side turn read and only serialize its private suffix.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any

from core.agent_core.agent.scratch import valid_name
from core.agent_core.ai.provider import ModelRequest
from core.agent_core.harness.context import MEMO_FILE, MIND_FILE
from core.agent_core.harness.projection import ContextView
from core.agent_core.messages import (
    AssistantMessage, Message, ToolResultMessage, Usage, UserMessage,
    message_from_dict, message_to_dict, usage_from_dict, usage_to_dict,
)


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_encode(value).encode()).hexdigest()


@dataclass(frozen=True)
class Freeze:
    session: str
    route: str
    point: int
    count: int
    cut: int
    skip: int
    pins: tuple[int, ...]
    mode: str
    reason: str
    boundary: str | None

    def fingerprint(self, view: ContextView, prompt: UserMessage, prefix: ModelRequest) -> str:
        # Compare the actual projection, not just the first/last IDs. A late tool result
        # can replace an interrupted placeholder without changing the unit's sequence.
        rows = []
        for unit in view.units[:self.count]:
            for entry, message in unit.entries:
                rendering = None
                if isinstance(message, AssistantMessage):
                    rendering = (message.hosted_render_epoch, message.hosted_render_rule,
                                 message.hosted_render_omitted, message.hosted_call_unretained)
                rows.append((unit.seq, entry.row_id if entry else None, message_to_dict(message), rendering))
        # The applied system and tool declarations can change without a transcript edit.
        # Hash what the side turn reads, not the underlying instruction files or credentials.
        return _digest([asdict(self), prefix.system, [asdict(spec) for spec in prefix.tools],
                        [message_to_dict(m) for m in prefix.messages], prefix.supports_images, prefix.speaks_by_send,
                        view.compaction.payload if view.compaction else None,
                        sorted(view.opaque_refused, key=repr), rows, message_to_dict(prompt)])


@dataclass(frozen=True)
class Step:
    base: Freeze
    fingerprint: str
    messages: tuple[Message, ...]
    rounds: int
    repair: str | None
    closed: bool
    files: dict[str, str] | None
    usage: Usage | None
    complete: bool

    def encode(self) -> str:
        record = dict(
            version=1, base=asdict(self.base), fingerprint=self.fingerprint,
            messages=[message_to_dict(m) for m in self.messages], rounds=self.rounds,
            repair=self.repair, closed=self.closed, files=self.files,
            usage=usage_to_dict(self.usage) if self.usage is not None else None, complete=self.complete,
        )
        return _encode([_digest(record), record])

    @classmethod
    def decode(cls, data: str, session: str) -> Step:
        checksum, record = json.loads(data)
        if checksum != _digest(record) or record.pop("version") != 1:
            raise ValueError("invalid checkpoint work")
        info = record.pop("base")
        info["pins"] = tuple(info["pins"])
        base = Freeze(**info)
        if not (base.session == session and base.reason in {"threshold", "overflow"}
                and base.mode in {"normal", "rolling"} and 0 <= base.skip < base.cut < base.count
                and all(type(seq) is int and 0 < seq <= base.point for seq in base.pins)):
            raise ValueError("invalid checkpoint base")
        files = record.get("files")
        if files is not None and not all(valid_name(k) and isinstance(v, str) for k, v in files.items()):
            raise ValueError("invalid checkpoint files")
        if record["usage"] is not None:
            record["usage"] = usage_from_dict(record["usage"])
        step = cls(base, messages=tuple(message_from_dict(m) for m in record.pop("messages")), **record)
        step._validate()
        return step

    @property
    def reply(self) -> AssistantMessage:
        """A complete step ends in either the reply or the results of its one edit answer."""
        message = self.messages[0] if isinstance(self.messages[-1], ToolResultMessage) else self.messages[-1]
        assert self.complete and isinstance(message, AssistantMessage)
        return message

    def _validate(self) -> None:
        messages = iter(self.messages)
        rounds, repaired, complete = 0, False, False
        for message in messages:
            if complete or not isinstance(message, AssistantMessage):
                raise ValueError("unexpected checkpoint message")
            if message.stop_reason == "tool_use" and message.tool_calls:
                rounds += 1
                for call in message.tool_calls:
                    result = next(messages, None)
                    if not isinstance(result, ToolResultMessage) or (result.tool_call_id, result.tool_name) != (call.id, call.name):
                        raise ValueError("missing checkpoint result")
                if self.complete and message is self.messages[0] and len(self.messages) == 1 + len(message.tool_calls):
                    if (self.closed or set(self.files or ()) != {MIND_FILE, MEMO_FILE}
                            or any(r.tool_name != "edit" or r.is_error for r in self.messages[1:])):
                        raise ValueError("invalid terminal checkpoint edits")
                    complete = True
            elif message.stop_reason == "stop" and not message.tool_calls:
                if not repaired and self.repair is not None:
                    if not isinstance(next(messages, None), UserMessage):
                        raise ValueError("missing checkpoint repair")
                    repaired = True
                else:
                    complete = True
            else:
                raise ValueError("unfinished checkpoint answer")
        if not self.messages or (rounds, repaired, complete) != (self.rounds, self.repair is not None, self.complete):
            raise ValueError("invalid checkpoint step")
