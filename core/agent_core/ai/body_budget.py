"""Leave one batch of old image occurrences out of a full replay, never out of storage."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Callable

from core.agent_core.ai import wire_json
from core.agent_core.messages import AssistantMessage, ImageBlock, TextBlock, ToolResultMessage, UserMessage


def _protected(messages, inputs):
    """Keep this Turn's question, and the last image Read of unfinished work across text tools."""
    remaining = Counter(inputs)
    protected = set()
    found_read = False
    past_read = False
    for i in reversed(range(len(messages))):
        message = messages[i]
        if isinstance(message, AssistantMessage):
            # End the Read search at an answer, not at a tool call. Still look for active inputs.
            if found_read or (message.stop_reason == "stop" and not message.tool_calls):
                past_read = True
        elif isinstance(message, UserMessage):
            # Match from the end: a reused token must not protect the old occurrence instead of the new one.
            for block in message.content:
                if isinstance(block, ImageBlock) and remaining[block.media_token]:
                    remaining[block.media_token] -= 1
                    protected.add(i)
        elif (not past_read and isinstance(message, ToolResultMessage) and message.tool_name.lower() == "read"
              and any(isinstance(b, ImageBlock) for b in message.content)):
            protected.add(i)
            found_read = True
    return protected


@dataclass
class BodyBudget:
    """Remember exact occurrences: eligibility can have holes (a question amid many tool results).

    An append, including a new Read of the same file, must not move the cut. A side request can
    inherit the conversation's omissions but can never publish a change to the conversation.
    """

    session: str
    purpose: str
    base: str
    chat: BodyBudget | None = None
    inputs: tuple[str, ...] = ()
    omitted: set[str] | None = None
    pending: bool = False
    candidates: list[tuple[str, str]] = field(default_factory=list)
    sizes: dict[str, int] = field(default_factory=dict)
    record: Callable | None = None
    scope: tuple = ()
    local: bool = True  # our ceiling is a target: it may only refuse what another batch would relieve

    def _record(self, new=None):
        try:
            value = self.record(self.scope, new) if self.record else None
            if isinstance(value, list) and all(isinstance(key, str) for key in value):
                return set(value)
        except Exception:
            logging.getLogger(__name__).warning("Optional image budget record unavailable")
        return set()

    def _load(self, loader, identity):
        self.record = getattr(loader, "image_cut", None) if identity else None
        self.scope = self.session, self.purpose, identity
        if self.omitted is None:
            self.omitted = self._record()
        return self.omitted

    def project(self, messages, loader, identity):
        self.candidates = []
        self.sizes.clear()
        boundary = next((i for i in reversed(range(len(messages))) if isinstance(messages[i], AssistantMessage)
                         and messages[i].stop_reason not in ("error", "aborted")), 0)
        if not boundary:
            return messages
        protected = _protected(messages, self.inputs)
        prefix = hashlib.sha256(self.base.encode())
        own = self._load(loader, identity)
        omitted = own | self.chat._load(loader, identity) if self.chat else own
        live = set()
        result = list(messages)
        for i, message in enumerate(messages[:boundary]):
            if isinstance(message, AssistantMessage) or not any(isinstance(b, ImageBlock) for b in message.content):
                continue
            # Vibey lists attachments in text. Read keeps the path in its paired call. Never empty
            # a message, invent placeholder text, or bind a reused token to a replaced history.
            prefix.update(f"/{i}/{getattr(message, 'tool_call_id', '')}/".encode())
            has_text = False
            for part in message.content:
                if isinstance(part, TextBlock):
                    has_text |= bool(part.text.strip())
                    data = part.text.encode(errors="surrogatepass")
                    prefix.update(len(data).to_bytes(8, 'big'))
                    prefix.update(data)
            drop = set()
            for j, block in enumerate(message.content):
                if not isinstance(block, ImageBlock):
                    continue
                token = block.media_token.encode()
                prefix.update(len(token).to_bytes(8, 'big') + token)
                key = prefix.hexdigest()
                if key in own:
                    live.add(key)
                if has_text and i not in protected:
                    if key in omitted:
                        drop.add(j)
                    else:
                        self.candidates.append((block.media_token, key))
            if drop:
                result[i] = replace(message, content=tuple(b for j, b in enumerate(message.content) if j not in drop))
        # Bound the next accepted write by this history, not the Session's lifetime. A shorter
        # side projection cannot retire the chat's cuts. Keep even temporarily protected matches.
        self.omitted = live
        return tuple(result)

    def measured(self, loaded):
        self.sizes = {token: len(image.data) for token, image in loaded.items() if image.data}

    def over(self, size: int) -> bool:
        return size > wire_json.MAX_BODY_BYTES and self.local and any(self.sizes.get(t) for t, _ in self.candidates)

    def shrink(self, local_bytes: int) -> bool:
        # Count only known base64 savings. A 413 gives no ceiling: take all eligible history once.
        need = local_bytes - wire_json.MAX_BODY_BYTES * 2 // 3
        batch = set()
        for token, key in self.candidates:
            if size := self.sizes.get(token):
                batch.add(key)
                need -= size
                if local_bytes and need <= 0:
                    break
        if not batch:
            return False
        self.omitted.update(batch)
        self.pending = True
        return True

    async def accepted(self):
        if self.pending:
            self.pending = False
            if len(self.omitted) <= 256:
                await asyncio.to_thread(self._record, sorted(self.omitted))
