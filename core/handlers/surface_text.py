"""Explicit text frames and bounded committed output pages; no server observer."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Mapping
import hashlib
import logging
import re
from uuid import uuid4

from core import surface_v1 as wire
from storage import surface_text as store

MAX_TEXT_CHARS = 2000


def request_id(frame: dict) -> str:
    value = frame.get("request_id")
    if not isinstance(value, str) or not wire.REQUEST_ID.fullmatch(value):
        raise wire.SurfaceError("invalid_request_id")
    return value


def transcript(frame: dict) -> tuple[str, str]:
    wire.fields(frame, {"type", "request_id", "text"})
    rid = request_id(frame)
    text = frame["text"]
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
        raise wire.SurfaceError("invalid_text")
    if any(ord(char) < 32 and char not in "\n\t\r" for char in text):
        raise wire.SurfaceError("invalid_text")
    try:
        text.encode("utf-8")
    except UnicodeError:
        raise wire.SurfaceError("invalid_text") from None
    return rid, text.strip()


_SPOKEN_MAIL_MENTION_RE = re.compile(r"@<mail:([^>]+)>")


def _spoken_mail_mention(address: str, mail_names: Mapping[str, str | None] | None) -> str:
    """Speak the owner's given name for a contact, never the address; unnamed falls back to the part before @."""
    addr = address.strip()
    if mail_names:
        name = mail_names.get(addr)
        if isinstance(name, str) and name.strip():
            return name.strip()
    local, sep, _ = addr.partition("@")
    return local.strip() if sep else ""


def spoken_text(
    text: str,
    display_name: str,
    bot: str = "main",
    mail_names: Mapping[str, str | None] | None = None,
) -> str:
    """Project Markdown prose; code, HTML, links and internal addresses are not speech."""
    from core.citations import without_citation_markers
    from core.handlers.device_voice import speech_prose
    from core.reply_enhancer import strip_silent_blocks
    from storage.agent_session_rows import SESSION_ID_ALPHABET

    text = without_citation_markers(strip_silent_blocks(text))
    # Mention labels are resolved at presentation time, never spoken as routing IDs.
    text = re.sub(r"@<bot:([^>]+)>", lambda match: display_name if match[1] == bot else "", text)
    text = _SPOKEN_MAIL_MENTION_RE.sub(lambda match: _spoken_mail_mention(match[1], mail_names), text)
    text = re.sub(r"(?:@<agent:[^>]+>|#<(?:ses|top)[^>]+>)", "", text)
    value = speech_prose(text)
    value = re.sub(r"\b(?:https?://|www\.)\S+", "", value)
    value = re.sub(r"\b(?:ses|top)[" + SESSION_ID_ALPHABET + r"]{10}\b|\bsf_[a-f0-9]{32}\b", "", value)
    value = re.sub(r"\bses_" + re.escape(bot) + r"\b", "", value)
    return re.sub(r"\s+", " ", value).strip()


def sentences(text: str):
    """Offsets count Python Unicode scalars over the exact emitted revision."""
    start = 0
    for match in re.finditer(r'[.!?。！？]+(?:["”’」』]+)?(?=\s|$)|[。！？]+', text):
        end = match.end()
        if text[start:end].strip():
            left = start + len(text[start:end]) - len(text[start:end].lstrip())
            yield left, end, text[left:end]
        start = end
    if text[start:].strip():
        left = start + len(text[start:]) - len(text[start:].lstrip())
        yield left, len(text), text[left:]


class TextConversation:
    """Only presentation and opaque pagination references live on a connection."""

    def __init__(self, connection, dispatch, display_name: str):
        self.connection = connection
        self.dispatch = dispatch
        self.display_name = display_name
        self.cursors: OrderedDict[str, tuple] = OrderedDict()

    async def _outputs(self, state, page):
        display_name = self.display_name
        if page["outputs"]:
            try:
                name = await asyncio.to_thread(store.presentation, self.connection.link)
            except wire.SurfaceError as error:
                if wire.request_error_policy(error) == "close":
                    raise
                name = None
            if name:
                display_name = name
            if not isinstance(display_name, str) or not display_name.strip():
                raise wire.SurfaceError("presentation_unavailable", 503)
        resolved_mail_names: dict[str, str | None] = {}
        if any("@<mail:" in row["text"] for row in page["outputs"]):
            try:
                resolved_mail_names = await asyncio.to_thread(
                    store.mail_names, self.connection.link, page["outputs"]
                )
            except Exception:
                resolved_mail_names = {}

        def project():
            outputs = []
            for row in page["outputs"]:
                text = (
                    spoken_text(row["text"], display_name, self.connection.link.bot, resolved_mail_names)
                    if resolved_mail_names
                    else spoken_text(row["text"], display_name, self.connection.link.bot)
                )
                outputs.append({**row, "turn_id": state["turn_id"], "text": text,
                    "revision": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    "sentences": [{"sentence_index": i, "start": start, "end": end, "text": part}
                                  for i, (start, end, part) in enumerate(sentences(text))]})
            return outputs

        return await asyncio.to_thread(project)

    @staticmethod
    def _context(state):
        return (state.get("turn_id"), state["completed"], state.get("delivery_id"))

    async def _page(self, rid, state, cursor):
        for _ in range(2):
            try:
                after = 0
                if cursor is not None:
                    position = self.cursors.get(cursor) if isinstance(cursor, str) else None
                    if position is None or position[0] != rid:
                        raise wire.SurfaceError("invalid_output_cursor", 409)
                    if position[1] != self._context(state):
                        raise wire.SurfaceError("output_context_changed", 409)
                    after = position[2]
                page = await asyncio.to_thread(store.output_page, self.connection.link, rid, state.get("turn_id"), after)
                # Lifecycle and rows come from one read snapshot. Completion or
                # carry between the two reads must restart pagination internally.
                current = page["lifecycle"]
                if self._context(current) != self._context(state):
                    raise wire.SurfaceError("output_context_changed", 409)
                state = current
                result = {"outputs": await self._outputs(state, page),
                          "outputs_complete": page["outputs_complete"]}
                if not page["outputs_complete"]:
                    token = uuid4().hex
                    self.cursors[token] = (rid, self._context(state), page["after"])
                    while len(self.cursors) > 128:
                        self.cursors.popitem(last=False)
                    result["outputs_cursor"] = token
                return state, result
            except wire.SurfaceError as error:
                policy = wire.request_error_policy(error)
                if policy == "close":
                    raise
                if policy == "refresh":
                    cursor = None
                    state = await asyncio.to_thread(store.lifecycle, self.connection.link, rid)
                    continue
                return state, {"outputs": [], "outputs_complete": False, "outputs_error": error.code,
                               "retryable": policy == "retry"}
            except Exception:
                # Projection is an optional boundary. Preserve the known lifecycle
                # and expose a fixed retryable failure, never dependency details.
                logging.getLogger(__name__).warning("Surface output projection unavailable")
                return state, {"outputs": [], "outputs_complete": False,
                               "outputs_error": "request_unavailable", "retryable": True}
        return state, {"outputs": [], "outputs_complete": False}

    async def frame(self, frame: dict) -> dict:
        rid = request_id(frame)
        created = False
        wake_failed = False
        if frame.get("type") == "input.text":
            rid, text = transcript(frame)
            state, created = await asyncio.to_thread(store.reserve, self.connection.link, rid, text)
            if state["dispatch_pending"]:
                # Hand off once to the bounded Controller Delivery dispatcher.
                # This callback never waits for a backend steer. Exact retries
                # deduplicate there while an attempt is queued or in progress.
                from storage.agent_session_rows import bot_session_id_for_handle
                from storage.db import get_cached_sqlite_engine

                def _resolve_sid() -> str:
                    with get_cached_sqlite_engine().connect() as conn:
                        return bot_session_id_for_handle(conn, self.connection.link.bot)

                try:
                    sid = await asyncio.to_thread(_resolve_sid)
                    response = await self.dispatch({"session_id": sid,
                                                    "user_message_id": state["delivery_id"]})
                    wake_failed = getattr(response, "status_code", 200) >= 400
                except Exception:
                    logging.getLogger(__name__).warning("Surface wake unconfirmed; reservation retained")
                    wake_failed = True
                state = await asyncio.to_thread(store.lifecycle, self.connection.link, rid)
            kind = "input.accepted"
        elif frame.get("type") == "request.status":
            wire.fields(frame, {"type", "request_id"}, {"outputs_cursor"})
            state = await asyncio.to_thread(store.lifecycle, self.connection.link, rid)
            kind = "request.status"
        else:
            raise wire.SurfaceError("invalid_frame")
        state, page = await self._page(rid, state, frame.get("outputs_cursor"))
        receipt = {"type": kind, **state, **page}
        if kind == "input.accepted":
            receipt["duplicate"] = not created
            if wake_failed and state["dispatch_pending"]:
                receipt.update(dispatch_error="dispatch_unconfirmed", retryable=True)
        return receipt
