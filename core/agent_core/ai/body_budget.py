"""Leave a batch of old image occurrences out of a full replay, never out of storage."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field, replace
from typing import Callable

from core.agent_core.ai import wire_json
from core.agent_core.messages import AssistantMessage, ImageBlock, TextBlock


@dataclass
class BodyBudget:
    """One Session, purpose and route. A cut names a prefix of image occurrences, not files.

    An append, including another Read of the very same file, must not move that cut. A fold or
    restored history with a different prefix must not apply the old ordinal to other pictures.
    """

    session: str
    purpose: str
    base: str
    marker: str | None = None
    pending: bool = False
    candidates: list[tuple[int, int, str, str]] = field(default_factory=list)
    sizes: dict[str, int] = field(default_factory=dict)
    record: Callable | None = None
    scope: tuple = ()

    def _record(self, new=None):
        try:
            return self.record(self.scope, new) if self.record else None
        except Exception:
            logging.getLogger(__name__).warning("Optional image budget record unavailable")
            return None

    def project(self, messages, loader, identity):
        self.candidates = []
        self.sizes.clear()
        boundary = next((i for i in reversed(range(len(messages))) if isinstance(messages[i], AssistantMessage)
                         and messages[i].stop_reason not in ("error", "aborted")), 0)
        prefix = hashlib.sha256(self.base.encode())
        self.record = getattr(loader, "image_cut", None) if identity else None
        self.scope = self.session, self.purpose, identity
        for i, message in enumerate(messages[:boundary]):
            if isinstance(message, AssistantMessage) or not any(isinstance(b, ImageBlock) for b in message.content):
                continue
            # Bind the occurrences to their message and path, not merely a list of reusable tokens.
            prefix.update(f"/{i}/{getattr(message, 'tool_call_id', '')}/".encode())
            for part in message.content:
                if isinstance(part, TextBlock):
                    data = part.text.encode(errors="surrogatepass")
                    prefix.update(len(data).to_bytes(8, 'big'))
                    prefix.update(data)
            # Vibey lists attachment paths in text. Read keeps its path in the paired call. Never
            # replace an image-only message with an empty (invalid) message or invent placeholder text.
            has_text = any(isinstance(b, TextBlock) and b.text.strip() for b in message.content)
            for j, block in enumerate(message.content):
                if isinstance(block, ImageBlock):
                    token = block.media_token.encode()
                    prefix.update(len(token).to_bytes(8, 'big') + token)
                    if has_text:
                        self.candidates.append((i, j, block.media_token, prefix.hexdigest()))
        if not self.candidates:
            self.pending = False
            return messages
        if self.marker is None:
            self.marker = self._record() or ""
        until = next((k + 1 for k, item in enumerate(self.candidates) if item[3] == self.marker), 0)
        if not until:
            self.pending = False
            return messages
        drop = {}
        for i, j, _, _ in self.candidates[:until]:
            drop.setdefault(i, set()).add(j)
        self.candidates = self.candidates[until:]
        result = list(messages)
        for i, positions in drop.items():
            result[i] = replace(messages[i], content=tuple(b for j, b in enumerate(messages[i].content) if j not in positions))
        return tuple(result)

    def measured(self, loaded):
        self.sizes = {token: len(image.data) for token, image in loaded.items() if image.data}

    def shrink(self, local_bytes: int) -> bool:
        # The exact POST includes all protocol overhead. Only count known base64 bytes as savings.
        # HTTP 413 does not tell us the upstream's ceiling: take all eligible history in one batch.
        need = local_bytes - wire_json.MAX_BODY_BYTES * 2 // 3
        cut = None
        for _, _, token, marker in self.candidates:
            if size := self.sizes.get(token):
                cut = marker
                need -= size
                if local_bytes and need <= 0:
                    break
        if cut is None:
            return False
        self.marker = cut
        self.pending = True
        return True

    async def accepted(self):
        if self.pending:
            self.pending = False
            await asyncio.to_thread(self._record, self.marker)
