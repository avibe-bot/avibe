"""Immutable Vibey history, independent of mutable transcript rows. Never a Web DTO."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.engine import Connection

from core.agent_core.harness.context import messages_tokens
from core.agent_core.harness.projection import context_view, open_tool_calls
from core.agent_core.harness.store import ContextEntry
from core.agent_core.messages import ImageBlock, message_from_dict, message_to_dict
from storage import agent_transcript, media_service, message_deliveries, messages_service
from storage.agent_runtime_transcript import read_runtime
from storage.models import messages
from storage.vibey_recovery import VIBEY_RECOVERY_INPUT_PREDICATE


class PointError(Exception):
    """Only stable machine codes, never private transcript data."""


@dataclass(frozen=True)
class Version:
    id: str
    body: bytes = field(repr=False)
    tokens: int
    # Optimistic concurrency, deliberately outside content identity.
    head: int
    carry: str


def check_idle(conn: Connection, session_id: str) -> None:
    # An accepted input can outlive its Turn (T3). A queued input is NOT accepted.
    if message_deliveries.active_turn(conn, session_id) or conn.scalar(text(
        "SELECT 1 FROM messages CROSS JOIN message_deliveries d ON d.message_id = messages.id "
        f"WHERE messages.session_id = :sid AND {VIBEY_RECOVERY_INPUT_PREDICATE} AND d.state = 'accepted' LIMIT 1"
    ), {"sid": session_id}):
        raise PointError("busy")


def display_ids(conn: Connection, session_id: str) -> list[str]:
    return list(conn.scalars(select(messages.c.id).where(
        messages.c.session_id == session_id, messages.c.type.in_(messages_service.TRANSCRIPT_TYPES),
    ).order_by(messages.c.created_at, messages.c.id)))


def capture(conn: Connection, session_id: str) -> Version:
    """Inside one SQLite read snapshot, off-loop. Same reader as load_for_preview.

    Do not publish derived capsules, build a live prompt, activate a route or
    export a request. context_view is the dry tick's canonical history before
    any adapter-specific transformations (which remain live on the next Turn).
    """
    check_idle(conn, session_id)
    head = agent_transcript._next_context_seq(conn, session_id) - 1
    runtime, _ = read_runtime(conn, session_id)
    if open_tool_calls(runtime.entries):
        raise PointError("busy")
    view = context_view(runtime.entries)
    input_ids = [unit.lead.row_id for unit in view.units if unit.lead.kind == "input"]
    typed = {}
    for start in range(0, len(input_ids), 500):
        for mid, kind, value in conn.execute(select(messages.c.id, messages.c.type, messages.c.content_text)
                                              .where(messages.c.id.in_(input_ids[start:start + 500]))):
            typed[mid] = {"type": kind, "typed": (value or "") if kind == "user" else None}

    media = {}

    def encode(row: ContextEntry, message=None) -> dict[str, Any]:
        record = {"session_id": row.session_id, "context_seq": row.context_seq, "kind": row.kind, "row_id": row.row_id}
        if message is None:
            return {**record, "payload": row.payload}
        for block in message.content:
            if isinstance(block, ImageBlock) and block.media_token not in media:
                registration = media_service.get_by_token(conn, block.media_token)
                if not registration or registration.get("revoked_at"):
                    raise PointError("unavailable")
                media[block.media_token] = registration
        record["message"] = message_to_dict(message)
        if row.kind == "input":
            record["input"] = typed[row.row_id]
        if row.row_id in view.edited:
            record["edit"] = "clear_old_tool_result" if row.row_id in view.cleared else "fit_tool_result"
        return record

    # Do not sort nested keys: a provider may serialize tool arguments in insertion order.
    document = {
        "format": 1,
        "units": [[encode(row, message) for row, message in unit.entries] for unit in view.units],
        "compaction": encode(view.compaction) if view.compaction else None,
        "state": view.state,
        "media": media,
        "display": display_ids(conn, session_id),
    }
    body = json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    return Version(hashlib.sha256(body).hexdigest(), body, messages_tokens(view.messages), head, runtime.carry_projection)


def decode(version_id: str, body: bytes) -> tuple[dict, tuple[ContextEntry, ...]]:
    """Verify and materialize detached, already edited units. Never replay calls."""
    if hashlib.sha256(body).hexdigest() != version_id:
        raise PointError("unavailable")
    document = json.loads(body)
    if document["format"] != 1:
        raise PointError("unavailable")
    entries = [
        ContextEntry(item["session_id"], item["context_seq"], item["kind"], item["row_id"],
                     message_from_dict(item["message"]))
        for unit in document["units"] for item in unit
    ]
    if document["compaction"]:
        entries.append(ContextEntry(**document["compaction"]))
    return document, tuple(sorted(entries, key=lambda entry: entry.context_seq))
