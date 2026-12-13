"""Immutable Vibey history, independent of mutable transcript rows. Never a Web DTO."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.engine import Connection

from core.agent_core.harness.context import messages_tokens
from core.agent_core.harness.projection import context_view, open_tool_calls
from core.agent_core.harness.store import ContextEntry
from core.agent_core.messages import AssistantMessage, ImageBlock, message_from_dict, message_to_dict
from storage import agent_transcript, media_service, message_deliveries, messages_service, prompt_overrides
from storage.agent_runtime_transcript import read_runtime
from storage.context_boundary import SETTING_KEY, display_rows, latest
from storage.delivery_states import DELIVERY_STATE_MATRIX
from storage.models import messages
from storage.vibey_recovery import VIBEY_RECOVERY_INPUT_PREDICATE


class PointError(Exception):
    """Only stable machine codes, never private transcript data."""


@dataclass(frozen=True)
class Head:
    head: int
    carry: str
    display_head: tuple[int, str | None]


@dataclass(frozen=True)
class Version(Head):
    id: str
    body: bytes = field(repr=False)
    tokens: int


_PENDING_INPUT = text(
    "SELECT 1 FROM messages CROSS JOIN message_deliveries d ON d.message_id = messages.id "
    "CROSS JOIN session_turns t ON t.id=d.turn_id "
    f"WHERE messages.session_id = :sid AND {VIBEY_RECOVERY_INPUT_PREDICATE} "
    "AND d.state = 'accepted' AND t.backend = 'vibey' LIMIT 1"
)


_RECOVERING = tuple(state for state, policy in DELIVERY_STATE_MATRIX.items() if policy.run_cancel == "turn_owner")
_PENDING_DELIVERY = (
    "SELECT 1 FROM message_deliveries WHERE session_id=? AND state IN (" + ",".join("?" * len(_RECOVERING)) + ") LIMIT 1"
)


def check_idle(conn: Connection, session_id: str) -> None:
    # An accepted input can outlive its Turn (T3). A queued input is NOT accepted.
    if (message_deliveries.recovery_turns(conn, session_id)
            or conn.exec_driver_sql(_PENDING_DELIVERY, (session_id, *_RECOVERING)).first()
            or conn.scalar(_PENDING_INPUT, {"sid": session_id})):
        raise PointError("busy")


def display_ids(conn: Connection, session_id: str) -> list[str]:
    return display_rows(conn, session_id, messages_service.TRANSCRIPT_TYPES)


def display_head(conn: Connection, sid: str) -> tuple[int, str | None]:
    # Invalidate a capture spanning a disable/re-enable: disabled writers do
    # not advance the display revision, but they still stamp returned rows.
    revision = conn.exec_driver_sql("SELECT revision FROM context_display_heads WHERE session_id=?", (sid,)).scalar()
    return revision or 0, conn.exec_driver_sql("SELECT updated_at FROM state_meta WHERE key=?", (SETTING_KEY,)).scalar()


def settled(conn: Connection, session_id: str):
    check_idle(conn, session_id)
    head = agent_transcript._next_context_seq(conn, session_id) - 1
    runtime, _ = read_runtime(conn, session_id)
    if open_tool_calls(runtime.entries):
        raise PointError("busy")
    return Head(head, runtime.carry_projection, display_head(conn, session_id)), runtime


def capture(conn: Connection, session_id: str) -> Version:
    """Inside one SQLite read snapshot, off-loop. Same reader as load_for_preview.

    Do not publish derived capsules, build a live prompt, activate a route or
    export a request. context_view is the dry tick's canonical history before
    any adapter-specific transformations (which remain live on the next Turn).
    """
    head, runtime = settled(conn, session_id)
    view = context_view(runtime.entries)
    memo = view.compaction.payload if view.compaction else {}
    summarized = memo.get("summarized_to_seq", 0) if "memo" in memo else 0
    visible = {unit.lead.row_id for unit in view.units}
    # Do not freeze extra rows kept solely for an old usage anchor.
    inputs = [row for row in runtime.entries if row.kind == "input" and
              (row.context_seq > summarized or row.row_id in visible)]
    typed = {row.row_id: row.payload["saved_input"] for row in inputs if "saved_input" in row.payload}
    input_ids = [row.row_id for row in inputs if row.row_id not in typed]
    for start in range(0, len(input_ids), 500):
        for mid, kind, value in conn.execute(select(messages.c.id, messages.c.type, messages.c.content_text)
                                              .where(messages.c.id.in_(input_ids[start:start + 500]))):
            typed[mid] = {"type": kind, "typed": (value or "") if kind == "user" else None}

    # Retain the winning events with their real identities. Never synthesize a
    # sequence number or reintroduce an edit targeting a condensed-away result.
    edits = {row.payload["target_event_id"]: row for row in runtime.entries if row.kind == "context_edit"}
    state = next((row for row in reversed(runtime.entries) if row.kind == "agent_state"), None)
    media = {}

    def encode(row: ContextEntry, message=None) -> dict[str, Any]:
        record = {"session_id": row.session_id, "context_seq": row.context_seq, "kind": row.kind,
                  "row_id": row.row_id, "created_at": row.created_at}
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
        if isinstance(message, AssistantMessage):
            # The message codec intentionally excludes these response-row facts.
            record["render"] = {key: getattr(message, key) for key in (
                "hosted_call_unretained", "hosted_render_epoch", "hosted_render_rule", "hosted_render_omitted",
            ) if getattr(message, key) is not None}
        if row.kind == "tool_result":
            if "details" in row.payload:
                record["payload"] = {"details": row.payload["details"]}
            if row.row_id in edits:
                record["edit"] = encode(edits[row.row_id])
        return record

    # Do not sort nested keys: a provider may serialize tool arguments in insertion order.
    document = {
        "format": 1,
        "units": [[encode(row, message) for row, message in unit.entries] for unit in view.units],
        "compaction": encode(view.compaction) if view.compaction else None,
        "state": encode(state) if state and view.state else None,
        "media": media,
        "display": display_ids(conn, session_id),
    }
    # Runtime also keeps unsummarized inputs outside the projected units
    # (e.g. the first v5 memo over a legacy checkpoint). Keep their sources.
    extra = [encode(row, row.message) for row in inputs if row.row_id not in visible]
    if extra:
        document["memo_inputs"] = extra
    # Local history only: a fork inherits context but neither its parent's
    # display nor its Session-scoped prompt edits. Preserve the old hash when
    # the feature has never been used.
    boundary = latest(conn, [(session_id, None)])
    if boundary:
        previous, _ = boundary.read(conn)
        if "rewrite" in previous:
            document["rewrite"] = previous["rewrite"]
    overrides = prompt_overrides.list_overrides(conn, session_id)
    if overrides:
        document["overrides"] = [asdict(row) for row in overrides]
    return pack(head, document, messages_tokens(view.messages))


def pack(head: Head, document: dict, tokens: int) -> Version:
    body = json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    return Version(head.head, head.carry, head.display_head, hashlib.sha256(body).hexdigest(), body, tokens)


def decode(version_id: str, body: bytes) -> tuple[dict, tuple[ContextEntry, ...]]:
    """Verify and materialize detached, already edited units. Never replay calls."""
    if hashlib.sha256(body).hexdigest() != version_id:
        raise PointError("unavailable")
    document = json.loads(body)
    if document["format"] != 1:
        raise PointError("unavailable")
    entries = [ContextEntry(**document[key]) for key in ("compaction", "state") if document[key]]
    for unit in (*document["units"], document.get("memo_inputs", [])):
        for record in unit:
            item = dict(record)
            if "input" in item:
                item["payload"] = {"saved_input": item.pop("input")}  # memo only, not provider content
            if "edit" in item:
                entries.append(ContextEntry(**item.pop("edit")))
            message = message_from_dict(item.pop("message"))
            if isinstance(message, AssistantMessage):
                message = replace(agent_transcript._with_response_metadata(message, item.pop("render")),
                                  transcript_row_id=item["row_id"])
            entries.append(ContextEntry(**item, message=message))
    return document, tuple(sorted(entries, key=lambda entry: entry.context_seq))
