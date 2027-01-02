"""C-5 transcript store over the ``messages`` and ``agent_events`` tables.

The Avibe Agent's model context is Avibe's own rows, with no second copy
(``docs/plans/agent-core-contracts/transcript.md``). A row is in a Session's
context exactly when its ``context_seq`` is non-null:

* inputs are existing ``messages`` rows (``user``, ``harness``,
  ``agent_initiated``, ``annotation``); consuming one sets its ``context_seq``
  and ``content_json.model`` once;
* responses are new ``assistant`` / ``result`` / ``error`` rows with
  ``content_json.model`` (with the C-9 request facts when the loop gives them)
  and a rendered ``content_text``;
* tool results, checkpoints, context edits, and hook and guard state are new
  ``agent_events`` rows with ``visibility='context'``;
* audit rows (C-9: a conversation attempt's usage, a checkpoint turn with its
  own attempts) are ``agent_events`` rows with ``visibility='audit'`` and no
  ``context_seq``: never context.

Every entry carries its row's ``created_at`` as epoch seconds, as written and
as loaded (C-9 reads a response's to tell a cold provider cache after a
restart). ``append_payloads`` commits several payload rows in one transaction.
A checkpoint row rewrites its Session's ``session_digests`` row in the same one:
the mind, memo, and now that other Sessions recall it by.

Allocation. Every write takes SQLite's writer lock before its first read
(``reserve_write_lock``) and runs under a per-Session lock, so
``max(context_seq over both tables) + 1`` cannot be allocated twice, across
tasks or processes; the partial unique indexes back the rule.

Attribution. Inserted rows take ``platform`` and ``scope_id`` from the Turn's
initial input: the latest consumed input names its Turn through its accepted
Delivery, and that Turn's initial Delivery names the input row. That is the
channel the Turn answers, where ``persist_agent_message`` attributes the same
output, and a steer from another surface does not re-home the reply. An input
without a Delivery link stands for itself. ``agent_events.turn_id`` is that
Turn.

Fork (C-10 ``fork.md``). A child inherits its source's context rows up to its
fork point, read from the top-level Session metadata ``fork_source_session_id``
and ``fork_source_context_seq`` and followed through the source's own fork. The
point is resolved once, when the fork is reserved (``resolve_fork_point``), and
is settled, so a child never inherits an open call; rows that receive a
``context_seq`` later can never move into or out of the prefix. A fork without
that key (a released fork, or one from another backend) inherits nothing. The
child's own rows continue from the point plus one.

Display. A response row commits with the display text its renderer gives it.
Its display columns (``content_text``, the display keys of ``content_json``,
type ``result`` or ``error``) are written again when the dispatcher delivers
it, exactly as for the other backends' rows (``persist_agent_message`` with
``existing_row_id``). The transcript payload, ``content_json.model``, never
changes after commit. A final whose ``final_outcome`` failed commits as
``error``.

Generated images. A committed row that names a generated image (a hosted
record's ``images``) registers each file in ``media_objects`` in its own
transaction, as an input snapshot is registered: the media sweep keeps exactly
the files some row registers (``vibey-hosted-tools.md`` §7.3).

Contention. A write whose transaction meets another writer holding SQLite
(``SQLITE_BUSY``) rolls back and runs again whole. During a Vibey Turn, wait
up to two minutes on the loop, still under the Session's lock: each attempt allocates
and re-reads afresh, and its rows are exposed only by its commit. A write that
never gets the writer raises, so no uncommitted entry is taken as written.

Cancellation. A worker thread cannot be interrupted, so a cancelled write keeps
the Session's lock until its transaction settles. A Turn can stop between
attempts: when a write call returns or raises, the rows already show whether
it committed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Any, AsyncIterator, Awaitable, Callable, Literal, Mapping, Optional, Sequence, TypeVar

from sqlalchemy import and_, bindparam, func, literal, literal_column, or_, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, Engine

from config.json_time import utc_now_iso_z
from core.read_attribution import track_read_op
from core.agent_core.harness.fork import ForkPointError, fork_point, latest_cut
from core.agent_core.harness.projection import is_reset_payload, open_tool_calls
from core.agent_core.harness.runtime import RunTranscript
from core.agent_core.harness.store import ContextEntry, EntryKind
from core.agent_core.hosted_continuations import pending_hosted
from core.agent_core.messages import (
    AssistantMessage,
    RefusalNotice,
    RefusalRecovery,
    HostedRecord,
    HostedToolBlock,
    Origin,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    has_reply,
    UserMessage,
    message_from_dict,
    message_to_dict,
    require_json_value,
)
from storage import agent_events_service, media_service, message_deliveries as delivery_store, messages_service, session_cache
from storage.agent_session_rows import reserve_write_lock
from storage.archive_reads import projection
from storage.archive_writes import rehydrate
from storage.context_boundary import latest as latest_return
from storage.db import _is_sqlite_busy, retry_sqlite_write, try_read_index
from storage.message_search_index import _capped_busy_timeout
from storage.delivery_states import CLAIMABLE_QUEUE_STATES, FENCE_STATES
from storage.message_deliveries import TURN_OWNER_STATES
from storage.models import (
    MESSAGE_TURN_ID_SQL,
    agent_events,
    agent_sessions,
    message_deliveries,
    messages,
    payload_blobs,
    scopes,
    session_digests,
    session_turns,
    state_meta,
)
from storage.payload_blobs import BLOB_REF_KEY, hydrate_event_rows, hydrate_tool_result
from storage.vibey_recovery import VIBEY_RECOVERY_INPUT_PREDICATE
from vibe.message_types import TRANSCRIPT_COPY_KEY, UNFINISHED_KEY

INPUT_TYPES = ("user", "harness", "agent_initiated", "annotation")
#: On an input: what Avibe said above it that is not said again while the model sees it (``storage.in_sight``).
HEADER_SAID = "header_said"
# A final response is ``result``, or ``error`` when ``final_outcome`` says it failed:
# the row carries its outcome, as the other backends' terminal rows do. A final with
# nothing to show (a silent reply) is the hidden response type ``assistant``: context,
# but no transcript row, inbox reply, or unread result, as the other backends persist
# nothing visible for it. A non-final reply that pending input superseded is a reply
# all the same, ``result`` (docs/plans/reply-and-turn-end.md); released versions
# committed it as ``output``, which stays a response type.
FINAL_TYPES = ("result", "error")
RESPONSE_TYPES = ("assistant", "output", *FINAL_TYPES)
CONTEXT_VISIBILITY = "context"
AUDIT_VISIBILITY = "audit"
AuditKind = Literal["attempt", "fork_turn"]
_AUDIT_EVENT_TYPE: dict[str, str] = {"attempt": "model_attempt", "fork_turn": "fork_turn"}
# Only Vibey writes context rows; the Session's routed backend may change mid-Turn.
CONTEXT_WRITER = "vibey"
PAYLOAD_VERSION = 1

# Two bounded index seeks recover all route clocks; no per-Turn audit-history scan.
CACHE_ATTEMPTS_SQL = """
SELECT CASE WHEN json_valid(content_json) THEN json_extract(content_json, '$.cache_state') END AS state,
       CASE WHEN json_valid(content_json) THEN json_extract(content_json, '$.cache') END AS cache,
       CASE WHEN json_valid(content_json) THEN json_extract(content_json, '$.cache_attempts') END AS attempts
FROM agent_events
WHERE session_id = :session_id AND event_type = :event_type
ORDER BY created_at DESC, id DESC LIMIT 1
"""

CHECKPOINT_LENGTHS_SQL = """
SELECT metadata_json FROM agent_events
WHERE session_id = :session_id AND event_type = 'fork_turn'
ORDER BY created_at DESC, id DESC LIMIT 1
"""

CACHE_STATE_SQL = """
SELECT provider, model, record_json
FROM session_cache_state
WHERE session_id = :session_id
"""

PayloadKind = Literal["compaction", "context_edit", "agent_state", "replay_refusal"]
_EVENT_TYPE_BY_KIND: dict[str, str] = {
    "tool_result": "tool_result",
    "compaction": "context_compaction",
    "context_edit": "context_edit",
    "agent_state": "agent_state",
    "replay_refusal": "replay_refusal",
}
_KIND_BY_EVENT_TYPE = {event_type: kind for kind, event_type in _EVENT_TYPE_BY_KIND.items()}

# ``render(message, final=..., replied=...)``: a response row's commit-time display text; ``replied`` is
# the decision ``final_outcome`` takes.
DisplayRenderer = Callable[..., str]
_T = TypeVar("_T")
FinalOutcome = Literal["completed", "failed"]


def final_outcome(message: AssistantMessage, *, replied: Optional[bool] = None) -> FinalOutcome:
    """The Turn outcome of a committed final response.

    The one rule, shared by the row's type at commit and live settlement: a final
    that does not reply, or explicitly stopped at its output limit, failed. Whether
    it replies is the loop's decision (``has_reply``), taken as given; without one
    (``replied`` None), the response alone decides. Partial text must not turn a
    provider's incomplete final into a successful result. Pending-input responses
    are not finals. Failures only a live run can observe after the commit are
    applied by the live caller.
    """
    if replied is None:
        replied = has_reply(message)
    return "completed" if replied and message.stop_reason != "length" else "failed"


def _response_type(message: AssistantMessage, *, final: bool, display_text: str, replied: bool, superseded: bool) -> str:
    if not final:
        return "result" if superseded and display_text.strip() else "assistant"
    if final_outcome(message, replied=replied) == "failed":
        return "error"
    return "result" if display_text.strip() else "assistant"


#: What a response's display puts between two text blocks another block (a tool or hosted call, thinking) separates.
PARAGRAPH_BREAK = "\n\n"


def join_continuation(prefix: str, rest: str) -> str:
    """Only collapse a duplicated space at the cut, including inside a word or a code block."""
    if prefix.endswith(" ") and rest.startswith(" "):
        return prefix + rest[1:]
    return prefix + rest


def continued_display(message: AssistantMessage, prefix: str) -> AssistantMessage:
    """Restore Markdown context before filtering controls. Never send this display copy to the model."""
    if not prefix:
        return message
    for index, block in enumerate(message.content):
        if not isinstance(block, TextBlock) or not block.text:
            continue
        combined = join_continuation(prefix, block.text)
        offset = len(combined) - len(block.text)
        citations = tuple(
            replace(item, start=item.start + offset, end=item.end + offset)
            if item.start is not None and item.end is not None else item for item in block.citations or ()
        )
        first = replace(block, text=combined, citations=citations or None)
        return replace(message, content=(*message.content[:index], first, *message.content[index + 1:]))
    return message


def continuation_prefix(conn: Connection, session_id: str, turn_id: str, *, before: int | None = None) -> str:
    """The kept prose since the last reply. Read only this Turn and its exact context-copy IDs."""
    return _pending_prose(conn, session_id, turn_id, before)[1]


def _answer_boundary(table):
    """Only transcript inputs start a new answer. Stop and resume facts are private context."""
    return and_(table.c.type.in_(INPUT_TYPES), messages_service.exclude_context_facts(table.c.id))


def prefix_before_steer(conn: Connection, session_id: str, turn_id: str, inputs: tuple[str, ...]) -> tuple[str, str]:
    """Find the original response a new input left unfinished, including after restart."""
    first = conn.scalar(select(func.min(messages.c.context_seq)).where(
        messages.c.id.in_(inputs), messages.c.session_id == session_id, _answer_boundary(messages),
    ))
    return _pending_prose(conn, session_id, turn_id, first) if first is not None else ("", "")


def _pending_prose(conn: Connection, session_id: str, turn_id: str, before: int | None) -> tuple[str, str]:
    # Continue markers and their half copies are context, never display rows. A completed
    # answer (including a reply superseded by a steer) owns all earlier fragments.
    # Inputs are attributed by delivery, not by response metadata. Compute the
    # input boundary once, not once per tool step in a long Turn.
    incoming = messages.alias("incoming")
    boundary = select(func.max(incoming.c.context_seq)).where(
        incoming.c.session_id == session_id, incoming.c.context_seq.is_not(None), _answer_boundary(incoming),
    )
    if before is not None:
        boundary = boundary.where(incoming.c.context_seq < before)
    kept = literal_column(
        "CASE WHEN type = 'assistant' AND EXISTS "
        "(SELECT 1 FROM messages AS fact WHERE fact.id = 'continue:' || messages.id) "
        "THEN (SELECT json_extract(copy.content_json, '$.model.message') FROM messages AS copy "
        "WHERE copy.id = 'half:' || messages.id) END"
    )
    continued = literal_column(
        "type = 'assistant' AND trim(content_text, char(9,10,13,32)) <> '' AND "
        "json_extract(content_json, '$.model.message.stop_reason') NOT IN ('error', 'aborted')"
    )
    # Prefer the Turn expression index to a Session-wide ordered scan. Older
    # schemas without that index can still execute the same statement.
    query = select(messages.c.id, messages.c.type, kept, continued).where(
        literal_column(f"({MESSAGE_TURN_ID_SQL})") == turn_id, literal_column("+session_id") == session_id,
        messages.c.context_seq > func.coalesce(boundary.scalar_subquery(), 0),
        messages.c.type.in_((*RESPONSE_TYPES, "interim")),
    )
    if before is not None:
        query = query.where(messages.c.context_seq < before)
    rows = conn.execute(query.order_by(messages.c.context_seq.desc())).all()
    parts = []
    last = ""
    for row_id, kind, data, continued in rows:
        if kind != "assistant" or continued:
            break
        if data:
            last = last or row_id
            parts.append(render_text(message_from_dict(json.loads(data))))
    body = ""
    for part in reversed(parts):
        body = join_continuation(body, part)
    return last, body


def text_parts(message: AssistantMessage) -> list[tuple[str, TextBlock]]:
    """A response's text blocks as its display joins them: each non-empty block with what goes before it.

    Adjacent blocks are one span of prose and join as written: a provider may split
    its answer into many, as Anthropic does at every cited span. A paragraph break
    goes only where another block came between two of them.
    """
    parts: list[tuple[str, TextBlock]] = []
    separated = False
    for block in message.content:
        if not isinstance(block, TextBlock):
            separated = True
        elif block.text:
            parts.append((PARAGRAPH_BREAK if parts and separated else "", block))
            separated = False
    return parts


def render_text(
    message: AssistantMessage, *, final: bool = False, replied: bool = True
) -> str:
    """Default display copy of a response: its text blocks, verbatim, in order, joined as ``text_parts`` says."""
    return "".join(separator + block.text for separator, block in text_parts(message))


@dataclass(frozen=True)
class ModelRowIdentity:
    session_id: str
    seq: int
    row_id: str
    digest: bytes
    event: bool

    @classmethod
    def identify(cls, row: Mapping[str, Any]) -> ModelRowIdentity:
        event = 'event_type' in row
        identity = ('event_type', 'visibility', 'backend', 'turn_id') if event else ('type', 'author')
        facts = [row.get(k) for k in (*identity, 'source', 'content_json', 'metadata_json')]
        digest = hashlib.sha256()
        for value in facts:
            digest.update(repr(value).encode())
        return cls(row['session_id'], row['context_seq'], row['id'], digest.digest(), event)


class TranscriptError(RuntimeError):
    """A write the context rules refuse, or rows that cannot form a context."""

    # Only a model decode failure can qualify for an explicit recovery cut.
    # Keep the public error kind (historyUnreadable) unchanged.
    model_row: ModelRowIdentity | None = None
    model_end: int | None = None


@dataclass(frozen=True)
class _TurnOrigin:
    platform: str
    scope_id: Optional[str]
    turn_id: Optional[str]
    agent_name: Optional[str]
    backend: Optional[str]
    topic_start: bool = False


def first_omission_key(session_id: str) -> str:
    return f"vibey_first_omission:{session_id}"


def _work_id(session_id: str) -> str:
    return f"checkpoint_work:{session_id}"


def discard_checkpoint_work(conn: Connection, session_id: str) -> None:
    conn.execute(state_meta.delete().where(state_meta.c.key == _work_id(session_id)))


class SQLiteTranscriptStore:
    """``TranscriptStore`` over Avibe's tables.

    ``render(message, final=...)`` produces a response row's commit-time
    ``content_text``; the adapter supplies its display rendering, the default keeps
    the text blocks.
    """

    def __init__(self, engine: Engine, *, render: DisplayRenderer = render_text) -> None:
        self._engine = engine
        self._render = render
        self._locks: dict[str, asyncio.Lock] = {}
        self._turn_waits: dict[str, Callable[[float], Awaitable[None]]] = {}

    @asynccontextmanager
    async def turn_writes(self, session_id: str, wait: Callable[[float], Awaitable[None]]) -> AsyncIterator[None]:
        """The adapter holds this Session exclusively, including while settling its Turn."""
        self._turn_waits[session_id] = wait
        try:
            yield
        finally:
            del self._turn_waits[session_id]

    def forget(self, session_id: str) -> None:
        """Drop an idle Session's write lock; the next write creates it again."""
        lock = self._locks.get(session_id)
        if lock is not None and not lock.locked():
            del self._locks[session_id]

    # --- TranscriptStore ----------------------------------------------------

    async def load(self, session_id: str) -> Sequence[ContextEntry]:
        return await asyncio.to_thread(self._load, session_id)

    async def load_for_run(self, session_id: str) -> RunTranscript:
        """Read the checkpoint window and runtime facts, not the Session's lifetime.

        A released checkpoint without derived metadata is certified once off-loop.
        Publication compares the metadata read in that snapshot, so a concurrent
        repair or unrelated metadata writer cannot be overwritten.
        """
        snapshot, publications = await asyncio.to_thread(self._load_runtime, session_id)
        if publications:
            def publish(conn: Connection) -> None:
                for row_id, expected, updated in publications:
                    conn.execute(
                        agent_events.update()
                        .where(agent_events.c.id == row_id, agent_events.c.metadata_json == expected)
                        .values(metadata_json=updated)
                    )

            await self._write(session_id, publish)
        return snapshot

    async def load_tail_open_tool_calls(
        self,
        session_id: str,
    ) -> Optional[tuple[tuple[ContextEntry, ToolCallBlock], ...]]:
        """Fast tail check for open tool calls on the latest response.

        Returns the open ``(response_entry, call)`` pairs on the Session's latest
        committed response (or ``()`` when there is no response after the latest
        reset), or ``None`` when inconclusive so callers fall back to
        ``load_for_run``.
        """
        return await asyncio.to_thread(self._load_tail_open_tool_calls, session_id)

    def _load_tail_open_tool_calls(
        self,
        session_id: str,
    ) -> Optional[tuple[tuple[ContextEntry, ToolCallBlock], ...]]:
        with self._engine.connect() as conn, _history(conn, session_id):
            return load_tail_open_tool_calls(conn, session_id)

    async def load_for_preview(self, session_id: str, *, context_seq: int | None = None) -> RunTranscript:
        """Project a current or historical snapshot without publishing checkpoint metadata."""
        if context_seq is not None:
            return await asyncio.to_thread(self._preview_cut, session_id, context_seq)
        runtime, _ = await asyncio.to_thread(self._load_runtime, session_id, resume=False)
        return runtime

    def _preview_cut(self, session_id: str, seq: int) -> RunTranscript:
        from core.agent_core.harness.runtime import compact_runtime
        from storage.carry_projection import read_projection

        with self._engine.begin() as conn, _history(conn, session_id):
            rows = _context_entries(conn, session_id)
            if seq > (rows[-1].context_seq if rows else 0):
                raise ValueError("context_seq is beyond the committed context")
            mask = read_projection(conn, _ancestry(conn, session_id))
            if seq < mask.floor:
                raise ValueError("context_seq precedes the active version")
            return compact_runtime(list(mask.apply(row for row in rows if row.context_seq <= seq)))

    def _load_runtime(self, session_id: str, *, resume=True):
        from storage.agent_runtime_transcript import read_runtime

        with self._engine.begin() as conn, _history(conn, session_id, resume=resume):
            try:
                runtime, publications = read_runtime(conn, session_id)
            except TranscriptError as exc:
                if exc.model_row is not None:
                    exc.model_end = _next_context_seq(conn, session_id)
                raise
            # Session-local, never inherited. Read only the tiny metadata, not a checkpoint's entire
            # thinking/tool transcript. The newest audit without a retry hint supersedes all older ones.
            raw = conn.execute(text(CHECKPOINT_LENGTHS_SQL), {"session_id": session_id}).scalar()
            if raw:
                try:
                    metadata = json.loads(raw)
                except (TypeError, ValueError, RecursionError):
                    metadata = None
                if isinstance(metadata, dict) and isinstance(metadata.get("checkpoint_lengths"), dict):
                    runtime = replace(runtime, checkpoint_lengths=metadata["checkpoint_lengths"])
            return runtime, publications

    async def load_turn(self, session_id: str, turn_id: str) -> Sequence[ContextEntry]:
        """Load one durable Turn's own context, excluding older history and fork ancestry."""
        return await asyncio.to_thread(self._load, session_id, turn_id=turn_id)

    async def load_turn_response_metadata(
        self, session_id: str, turn_id: str
    ) -> Sequence[tuple[Mapping[str, Any], Optional[AssistantMessage]]]:
        """Read response recovery facts through the Turn index, never tool outputs.

        Newly written rows need only their small metadata. Older rows have no
        recovery projection, so decode their original immutable response instead.
        """
        def work() -> list[tuple[Mapping[str, Any], Optional[AssistantMessage]]]:
            query = text(
                "SELECT id, metadata_json, "
                "CASE WHEN json_type(metadata_json, '$.native_search_recovery') IS NULL "
                "THEN content_json END AS legacy_content "
                "FROM messages INDEXED BY ix_messages_turn_id "
                f"WHERE session_id = :session_id AND ({MESSAGE_TURN_ID_SQL}) = :turn_id "
                "AND context_seq IS NOT NULL AND type IN :response_types ORDER BY context_seq"
            ).bindparams(bindparam("response_types", expanding=True))
            result = []
            with self._engine.connect() as conn, projection(conn, [session_id]):
                rows = conn.execute(query, {
                    "session_id": session_id, "turn_id": turn_id, "response_types": RESPONSE_TYPES,
                }).mappings()
                for row in rows:
                    metadata = _json_object(row["metadata_json"], row["id"])
                    message = None
                    if row["legacy_content"] is not None:
                        model = _versioned(_json_object(row["legacy_content"], row["id"]).get("model"), row["id"])
                        message = _message(model.get("message"), AssistantMessage, row["id"])
                    result.append((metadata, message))
            return result

        return await asyncio.to_thread(work)

    async def claim_local_resume(self, session_id: str, turn_id: str, native_turn_id: str) -> bool:
        """Spend the person's single local-fault continuation under the Turn writer.

        The checkpoint survives a restart of this logical Turn. This is still the
        live adapter: a steer awaiting its receipt stays on its existing queue.
        """
        from core.restart_resume import restart_resume_plan, stop_requested
        from storage import message_deliveries as deliveries, turn_resume_checkpoints as checkpoints

        def claim(conn: Connection) -> bool:
            turn = deliveries.active_turn(conn, session_id)
            if (not turn or turn['id'] != turn_id or turn['backend'] != 'vibey'
                    or turn['native_turn_id'] != native_turn_id
                    or (checkpoints.get_in_connection(conn, turn_id) or {}).get('local_resume')
                    or not deliveries.person_began_turn(conn, turn_id)
                    or stop_requested(conn, turn) or restart_resume_plan(conn, turn) == 'unavailable'):
                return False
            checkpoints.upsert_in_connection(conn, {
                'turn_id': turn_id, 'session_id': session_id, 'backend': 'vibey', 'local_resume': True,
            })
            return True

        return await self._write(session_id, claim)

    async def release_unstored_steer(
        self, session_id: str, turn_id: str, message_id: str, expected_attempt_id: str,
    ) -> bool:
        """At a successful close, consume a racing receipt or release the exact untouched reservation.

        The adapter has closed admission and removed this item from its queue. Nothing reached
        the model. Reuse the Delivery (including its Run, Show event and send time); do not
        manufacture an unconsumed Message in the old Turn. A stale receipt loses its attempt CAS.
        """
        from core.session_turns import SessionTurnManager
        from storage import message_deliveries as deliveries

        def work(conn: Connection) -> bool:
            row = deliveries.get_delivery(conn, message_id)
            if not row or row['session_id'] != session_id:
                return False
            if row['state'] == 'accepted':
                return row['turn_id'] == turn_id and row['message_id'] == message_id
            attempt = row['current_attempt_id']
            if (attempt != expected_attempt_id or row['current_target_turn_id'] != turn_id
                    or row['current_receipt_outcome'] != 'accepted' or row['state'] != 'reconciling_steer'):
                return False
            active = conn.scalar(select(agent_sessions.c.status).where(agent_sessions.c.id == session_id)) == 'active'
            for member in deliveries.attempt_deliveries(conn, attempt):
                if not SessionTurnManager._record_definitive_delivery_attempt(
                    conn, member['id'], expected_version=member['version'], expected_states=('reconciling_steer',),
                    outcome='unread', next_state='queued' if active else 'retired',
                ):
                    raise RuntimeError('Lost Vibey steer reservation')
            return False

        return await self._write(session_id, work)

    async def consume_input(self, session_id: str, message_id: str, message: UserMessage) -> ContextEntry:
        if not isinstance(message, UserMessage):
            raise TypeError("consume_input takes a UserMessage")
        from storage.carry_members import RenderedInput

        rendered = message if isinstance(message, RenderedInput) else None
        if rendered is not None:
            message = UserMessage(rendered.content)
        model = _canonical({"version": PAYLOAD_VERSION, "message": message_to_dict(message)}, "input")

        def work(conn: Connection) -> ContextEntry:
            row = conn.execute(
                select(
                    messages.c.session_id,
                    messages.c.type,
                    messages.c.context_seq,
                    messages.c.content_json,
                    messages.c.metadata_json,
                    messages.c.created_at,
                ).where(messages.c.id == message_id)
            ).mappings().first()
            if row is None or row["session_id"] != session_id:
                raise TranscriptError(f"input {message_id} is not a message of Session {session_id}")
            if row["type"] not in INPUT_TYPES:
                raise TranscriptError(f"message {message_id} of type {row['type']!r} is not an input")
            content = _json_object(row["content_json"], message_id)
            seq = row["context_seq"]
            meta = _json_object(row["metadata_json"], message_id)
            render = {}
            if (
                rendered is not None
                and row["type"] == "harness"
                and meta.get("merged_delivery_ids")
            ):
                render = {
                    "header": rendered.header,
                    "body_text_block": rendered.body_text_block,
                    "files": [list(item) for item in rendered.files],
                    **({"image_lines": list(rendered.image_lines)} if rendered.image_lines else {}),
                    **({"quoted_body": True} if rendered.quoted_body else {}),
                    **({"line": rendered.line, "letters": list(rendered.letters)} if rendered.letters else {}),
                }
            if rendered is not None and rendered.handoff_chars:
                # Even a singleton can be carried: acceptance already spent the
                # switch marker, so its host context cannot be rebuilt on retry.
                render["handoff_chars"] = rendered.handoff_chars
            said = {HEADER_SAID: list(rendered.said)} if rendered is not None and rendered.said else {}
            active_message = message
            active_model = model
            alt_models = [model]
            if rendered is not None and rendered.unnumbered_room_header and row["type"] == "user":
                from core.agent_input import stamp_room_number
                from storage import room_numbers
                from storage.agent_session_rows import bot_handle_for_session
                from storage.rooms import room_of, shown_id

                try:
                    room = room_of(delivery_store.get_delivery(conn, message_id) or {"session_id": session_id})
                    number = room_numbers.number_for(conn, room, shown_id(message_id))
                except Exception:
                    import logging

                    logging.getLogger(__name__).warning("Could not read room number for %s", message_id, exc_info=True)
                else:
                    active_message = stamp_room_number(message, bot_handle_for_session(conn, room) or room, number)
                    if active_message is not message:
                        active_model = _canonical(
                            {"version": PAYLOAD_VERSION, "message": message_to_dict(active_message)}, "input"
                        )
                        alt_models.append(active_model)
            is_first = False
            try:
                from storage import turn_speech

                first_fn = getattr(turn_speech, "first_input", None)
                is_first = first_fn(conn, message_id) if callable(first_fn) else None
            except ImportError:
                is_first = False
            except Exception:
                import logging

                logging.getLogger(__name__).warning(
                    "Could not read first_input for %s", message_id, exc_info=True
                )
            if is_first:
                from core.agent_input import SPEAKING_AGAIN_LINE, SPEAKING_TRANSITION_LINE, stamp_speaking_transition

                news = SPEAKING_AGAIN_LINE if is_first == "again" else SPEAKING_TRANSITION_LINE
                if (
                    render
                    and isinstance(render.get("header"), str)
                    and news not in render["header"].splitlines()
                ):
                    render["header"] = news + "\n" + render["header"]
                if render.get("handoff_chars"):
                    render["handoff_chars"] = int(render["handoff_chars"]) + len(news) + 1
                base_with_transition = stamp_speaking_transition(message, news)
                active_message = stamp_speaking_transition(active_message, news)
                active_model = _canonical(
                    {"version": PAYLOAD_VERSION, "message": message_to_dict(active_message)}, "input"
                )
                alt_models.append(
                    _canonical(
                        {"version": PAYLOAD_VERSION, "message": message_to_dict(base_with_transition)}, "input"
                    )
                )
                alt_models.append(active_model)
            if seq is not None:
                # A replay may supply the decoded canonical message, without transient render bookkeeping.
                if render and render != meta.get("carry_render"):
                    raise TranscriptError(f"input {message_id} has different rendering facts")
                # A retried commit of the same input is the committed entry (including when
                # the first commit stored the unstamped line after a transient room-number error).
                stored_model = content.get("model")
                if stored_model not in alt_models:
                    raise TranscriptError(f"input {message_id} is already in the context")
                stored_msg = message_from_dict(stored_model["message"]) if stored_model != active_model else active_message
                return ContextEntry(
                    session_id, seq, "input", message_id, message=stored_msg,
                    payload={**stored_model, **_input_facts(row["type"], meta), **({"carry_render": render or meta["carry_render"]} if render or meta.get("carry_render") else {})},
                    created_at=_epoch(row["created_at"]),
                )
            seq = _next_context_seq(conn, session_id)
            conn.execute(
                messages.update()
                .where(messages.c.id == message_id, messages.c.context_seq.is_(None))
                .values(context_seq=seq, content_json=json.dumps({**content, "model": active_model}), updated_at=utc_now_iso_z(timespec="microseconds"),
                        **({"metadata_json": json.dumps({**meta, **({"carry_render": render} if render else {}), **said})} if render or said else {}))
            )
            return ContextEntry(
                session_id, seq, "input", message_id, message=active_message,
                payload={**active_model, **_input_facts(row["type"], meta), **({"carry_render": render or meta["carry_render"]} if render or meta.get("carry_render") else {})}, created_at=_epoch(row["created_at"])
            )

        return await self._write(session_id, work)

    async def load_cache_attempts(self, session_id: str) -> Sequence[Mapping[str, Any]]:
        """Merge legacy audit snapshots and current per-route state on a worker.

        State belongs only to this Session: a fork's inherited response facts are
        restored separately and must never see a parent's later mutable prefix.
        """
        from core.agent_core.harness.cache_metrics import CacheTracker

        def read():
            tracker = CacheTracker()
            with self._engine.connect() as conn, projection(conn, [session_id]):
                boundary = latest_return(conn, [(session_id, None)])
                for event_type in ("model_attempt", "fork_turn"):
                    row = conn.execute(text(CACHE_ATTEMPTS_SQL), {
                        "session_id": session_id, "event_type": event_type,
                    }).mappings().first()
                    if row is None:
                        continue
                    for field in ("state", "cache", "attempts"):
                        try:
                            raw = json.loads(row[field]) if row[field] else None
                            if field == "cache":
                                tracker.restore((), [raw])
                            elif isinstance(raw, list):
                                records = [item.get("cache") for item in raw if isinstance(item, dict)] if field == "attempts" else raw
                                tracker.restore((), records)
                        except (ValueError, TypeError, RecursionError):
                            continue
                for row in conn.execute(text(CACHE_STATE_SQL), {"session_id": session_id}).mappings():
                    try:
                        record = json.loads(row["record_json"])
                        if (isinstance(record, dict) and record.get("provider") == row["provider"]
                                and record.get("model") == row["model"]):
                            tracker.restore((), [record])
                    except (ValueError, TypeError, RecursionError):
                        continue
            return [record for record in tracker.latest.values()
                    if not boundary or record["context_seq"] >= boundary.seq]

        return await asyncio.to_thread(read)

    async def append_response(
        self,
        session_id: str,
        message: AssistantMessage,
        *,
        final: bool,
        request: Optional[Mapping[str, Any]] = None,
        cache: Optional[Mapping[str, Any]] = None,
        replied: Optional[bool] = None,
        superseded: bool = False,
        metadata: Optional[Mapping[str, Any]] = None,
        agent_name: Optional[str] = None,
        turn_id: Optional[str] = None,
    ) -> ContextEntry:
        if not isinstance(message, AssistantMessage):
            raise TypeError("append_response takes an AssistantMessage")
        row_metadata = dict(metadata or {})
        if turn_id is not None and any(
            isinstance(block, TextBlock) and block.text for block in message.content
        ):
            message = await asyncio.to_thread(self._clean_resumed_controls, session_id, turn_id, message, row_metadata)
        if message.error_kind == "overflow":
            row_metadata["overflow_partial"] = True
        if message.refusal_omitted is not None:
            row_metadata["refusal_omitted"] = list(message.refusal_omitted)
        if message.refusal_recovery is not None:
            row_metadata["refusal_recovery"] = asdict(message.refusal_recovery)
        if message.refusal_notice is not None:
            row_metadata["refusal_notice"] = asdict(message.refusal_notice)
        if message.refusal_quiet:
            row_metadata["refusal_quiet"] = True
        if message.hosted_call_unretained:
            row_metadata["hosted_call_unretained"] = True
        stored_message = _with_response_metadata(message, row_metadata)
        response: dict[str, Any] = {"version": PAYLOAD_VERSION, "message": message_to_dict(stored_message)}
        if request is not None:
            facts = dict(request)
            if "carry_projection" in facts:
                row_metadata["carry_projection"] = facts.pop("carry_projection")
            response["request"] = facts
        if cache is not None:
            response["cache"] = dict(cache)
        model = _canonical(response, "response")
        if replied is None:
            replied = has_reply(stored_message)
        # Only the display owns the whole document. The canonical response stays suffix-only.
        # This Session's transcript writer serializes appends; render before taking the write lock.
        display = stored_message
        if turn_id and message.stop_reason not in _UNFINISHED_STOP_REASONS and render_text(message).strip():
            def read_prefix() -> str:
                with self._engine.connect() as conn:
                    return continuation_prefix(conn, session_id, turn_id)

            display = continued_display(stored_message, await asyncio.to_thread(read_prefix))
        display_text = self._render(display, final=final, replied=replied)
        resolved_type = _response_type(
            message, final=final, display_text=display_text, replied=replied, superseded=superseded
        )

        from core.closing_slip import for_people, read

        for_a_person = await asyncio.to_thread(
            for_people, self._engine, session_id, display_text, final=final or superseded, silent="<silent" in render_text(display).lower()) if "{" in display_text else display_text
        prepared = {}

        def work(conn: Connection) -> ContextEntry:
            origin = _turn_origin(conn, session_id, agent_name, turn_id)
            seq = _next_context_seq(conn, session_id)
            row_metadata_for_write = dict(row_metadata)
            if origin.turn_id:
                row_metadata_for_write["turn_id"] = origin.turn_id
            hosted_media = _register_images(conn, origin.scope_id, session_id, prepared)
            if hosted_media:
                row_metadata_for_write["hosted_media"] = hosted_media
            stored_model = session_cache.compact_payload(conn, session_id, model)
            # Keep the model's response for recall and crash recovery, never
            # commit a visible (even briefly unread) copy in the shared chat.
            private = origin.topic_start and delivery_store.topic_only(conn, origin.turn_id, read=True)
            from storage import turn_speech

            spoken = turn_speech.facts(conn, origin.turn_id)
            hidden = (final or superseded) and spoken.get("speaks_by_send") is True
            shown = display_text
            if shown and not hidden:
                # A slip beside a command is for the system too, not a step.
                shown = read(shown).prose if spoken.get("slip") is True else for_a_person
            kind = 'assistant' if private or hidden or resolved_type == 'result' and not shown.strip() else resolved_type
            row = messages_service.append(
                conn,
                scope_id=origin.scope_id,
                session_id=session_id,
                platform=origin.platform,
                author="agent",
                source="agent",
                author_name=origin.agent_name,
                message_type=kind,
                private_topic=private,
                context_seq=seq,
                # Internal steps never need a later Session-wide mark-read write.
                read_on_insert=kind == "assistant",
                text='' if hidden else shown,
                content={"model": stored_model},
                metadata=row_metadata_for_write or None,
            )
            if stored_message.refusal_omitted:
                # An older binary can later certify a checkpoint without this
                # response. Keep the earliest binding in the same transaction,
                # independent of any one checkpoint and of later rollbacks.
                conn.exec_driver_sql(
                    "INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at "
                    "WHERE CAST(state_meta.value_json AS INTEGER) > ?",
                    (first_omission_key(session_id), str(seq), utc_now_iso_z(), seq),
                )
            if kind in ('result', 'error'):
                from storage.message_revisions import pending

                pending(conn, row)
            return ContextEntry(
                session_id, seq, "response", row["id"], message=replace(stored_message, transcript_row_id=row["id"]),
                payload=_with_carry_facts("response", stored_model, row_metadata), created_at=_epoch(row["created_at"]),
            )

        return await self._write(session_id, work, images=(stored_message, prepared))

    def _clean_resumed_controls(
        self, session_id: str, turn_id: str, message: AssistantMessage, metadata: dict[str, Any],
    ) -> AssistantMessage:
        """Remove resumed private controls before the response enters the transcript."""
        from core.reply_enhancer import resumed_control_cut

        inline = []
        for block in message.content:
            if isinstance(block, TextBlock) and block.text is not None:
                inline.append(block.text)
            elif inline:
                break
        body = "".join(inline)
        if not body:
            return message

        with self._engine.connect() as conn:
            response = conn.execute(
                select(messages.c.id, messages.c.context_seq)
                .where(
                    messages.c.session_id == session_id, messages.c.context_seq.is_not(None),
                    messages.c.type.in_(RESPONSE_TYPES),
                )
                .order_by(messages.c.context_seq.desc()).limit(1)
            ).first()
            if response is None:
                return message
            source_id = response.id.removeprefix("half:")
            turn = literal_column(f"({MESSAGE_TURN_ID_SQL})")
            original = conn.execute(select(
                messages.c.content_json, messages.c.context_seq,
                func.json_extract(messages.c.metadata_json, "$.interrupted_control").label("control"),
            ).where(
                messages.c.id == source_id, messages.c.session_id == session_id, turn == turn_id,
            )).first()
            if original is None:
                return message
            if conn.scalar(select(messages.c.id).where(
                messages.c.session_id == session_id, messages.c.context_seq > response.context_seq,
                _answer_boundary(messages),
            ).limit(1)) is not None:
                return message

            previous = message_from_dict(json.loads(original.content_json)["model"]["message"])
            if not isinstance(previous, AssistantMessage) or previous.stop_reason != "error":
                return message
            prefix = continuation_prefix(conn, session_id, turn_id, before=original.context_seq)
            if response.id.startswith("half:"):
                if conn.scalar(select(messages.c.id).where(messages.c.id == f"continue:{source_id}")) is None:
                    return message
            elif not prefix:
                # A control-only cut has no new context copy. It still belongs to
                # the explicit continuation whose earlier text is already kept.
                return message
            previous = continued_display(previous, prefix)
        # A control-only response has no new half. Its raw private words were
        # discarded before commit; only its Markdown-checked parser state remains.
        prior = original.control or render_text(previous)
        length, control = resumed_control_cut(prior, body, interrupted=message.stop_reason == "error")
        assert 0 <= length <= len(body)
        if control and message.stop_reason == "error":
            metadata["interrupted_control"] = control
        if not length:
            return message
        content = []
        for block in message.content:
            if length and isinstance(block, TextBlock) and block.text is not None:
                if length >= len(block.text):
                    length -= len(block.text)
                    continue
                citations = tuple(
                    replace(item, start=item.start - length, end=item.end - length)
                    for item in block.citations or () if item.start is not None and item.end is not None and item.start >= length
                )
                block = replace(block, text=block.text[length:], citations=citations or None)
                length = 0
            content.append(block)
        return replace(message, content=tuple(content))

    async def append_stream_continuation(
        self, session_id: str, turn_id: str, row_id: str, origin: Origin, body: str,
    ) -> None:
        """Keep the shown prose and a resume instruction, without replaying the failed response's native parts."""
        def work(conn: Connection) -> None:
            mid = f"continue:{row_id}"
            if conn.scalar(select(messages.c.id).where(messages.c.id == mid)):
                return
            at = utc_now_iso_z(timespec="microseconds")
            _append_half_copy(conn, session_id, turn_id, f"half:{row_id}", at, origin, body)
            fact = UserMessage((TextBlock(
                text="[The connection to the model was lost while writing the preceding answer. "
                "Continue at the very character where it stopped, without repeating the text already written. "
                "Your text is joined to it exactly as it comes: begin with a space if a new word begins there, "
                "with none if the word goes on or a space already stands there.]",
            ),))
            conn.execute(messages.insert().values(
                id=mid, session_id=session_id, platform="avibe", author="system", source="harness",
                type="agent_initiated", content_json=json.dumps({"model": {
                    "version": PAYLOAD_VERSION, "message": message_to_dict(fact),
                }}), metadata_json=json.dumps({"half_of_turn": turn_id}),
                created_at=at, updated_at=at, read_at=at, context_seq=_next_context_seq(conn, session_id),
            ))

        await self._write(session_id, work)

    async def append_delivered_stream_tail(self, session_id: str, turn_id: str, origin: Origin, body: str) -> None:
        """Keep the final fragment of an interrupted answer accepted by the IM transport."""
        def work(conn: Connection) -> None:
            _append_terminal_half(conn, session_id, turn_id, utc_now_iso_z(timespec="microseconds"), origin, body)

        await self._write(session_id, work)

    async def append_tool_result(
        self,
        session_id: str,
        message: ToolResultMessage,
        *,
        details: Mapping[str, Any],
        agent_name: Optional[str] = None,
        turn_id: Optional[str] = None,
        display_facts: Optional[tuple[str, Mapping[str, Any]]] = None,
    ) -> ContextEntry:
        if not isinstance(message, ToolResultMessage):
            raise TypeError("append_tool_result takes a ToolResultMessage")
        payload: dict[str, Any] = {"version": PAYLOAD_VERSION, "message": message_to_dict(message)}
        if details:
            payload["details"] = dict(details)
        payload = _canonical(payload, "tool result")
        prepared = {}

        def work(conn: Connection) -> ContextEntry:
            # A call instance is settled once, whoever writes (a run, T2 at resume, a
            # recovery pass): checked under the writer lock, so a racing second writer
            # gets the first result back instead of a duplicate.
            with track_read_op("transcript_tool_settle") as span:
                settled = _settled_result(conn, session_id, message.tool_call_id)
                span.rows = int(settled is not None)
            if settled is not None:
                return settled
            entry = self._append_event(conn, session_id, "tool_result", payload, message, agent_name, turn_id,
                                       prepared=prepared)
            if display_facts is not None:
                response_id, facts = display_facts
                if response_id and facts:
                    from storage import tool_activity_service

                    tool_activity_service.record_display_facts(
                        conn,
                        session_id=session_id,
                        response_id=response_id,
                        call_id=message.tool_call_id,
                        **dict(facts),
                    )
            return entry

        return await self._write(session_id, work, images=(message, prepared))

    async def append_tool_result_with_display_facts(
        self,
        session_id: str,
        message: ToolResultMessage,
        *,
        details: Mapping[str, Any],
        response_id: str,
        display_facts: Mapping[str, Any],
        agent_name: Optional[str] = None,
        turn_id: Optional[str] = None,
    ) -> ContextEntry:
        return await self.append_tool_result(
            session_id,
            message,
            details=details,
            agent_name=agent_name,
            turn_id=turn_id,
            display_facts=(response_id, display_facts),
        )

    async def record_tool_started(
        self,
        session_id: str,
        *,
        response_id: str,
        call_id: str,
        started_at: str,
    ) -> bool:
        """Durably record ``started_at`` before executing a call on an error/aborted response.

        Keeps that the call ran, if the process ends before its ``tool_result`` commits.
        """
        if not response_id or not call_id or not started_at:
            return False

        def work(conn: Connection) -> bool:
            from storage import tool_activity_service

            return tool_activity_service.record_display_facts(
                conn,
                session_id=session_id,
                response_id=response_id,
                call_id=call_id,
                started_at=started_at,
            )

        return await self._write(session_id, work)

    async def append_payload(
        self, session_id: str, kind: PayloadKind, payload: Mapping[str, Any], *, agent_name: Optional[str] = None,
        turn_id: Optional[str] = None,
    ) -> ContextEntry:
        return (await self.append_payloads(
            session_id, [(kind, payload)], agent_name=agent_name, turn_id=turn_id
        ))[0]

    async def append_payloads(
        self,
        session_id: str,
        entries: Sequence[tuple[PayloadKind, Mapping[str, Any]]],
        *,
        agent_name: Optional[str] = None,
        turn_id: Optional[str] = None,
    ) -> list[ContextEntry]:
        """Several payload rows in order, in one transaction: all of them or none (C-9 section 10)."""
        rows = [(kind, _payload(kind, payload)) for kind, payload in entries]

        def work(conn: Connection) -> list[ContextEntry]:
            return [self._append_event(conn, session_id, kind, data, None, agent_name, turn_id) for kind, data in rows]

        return await self._write(session_id, work)

    async def checkpoint_work(self, session_id: str) -> str | None:
        """Unpublished steps belong to this Session only, never to a fork or a context snapshot."""
        def read():
            with self._engine.connect() as conn:
                # Unlike runtime_records, state_meta is private to the service even on rollback.
                return conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _work_id(session_id)))

        return await asyncio.to_thread(read)

    async def save_checkpoint_work(self, session_id: str, data: str | None) -> None:
        """A single replacement, joined on cancellation just like a transcript commit."""
        def write(conn: Connection):
            if data is None:
                discard_checkpoint_work(conn, session_id)
                return
            values = dict(value_json=data, updated_at=utc_now_iso_z())
            stmt = sqlite_insert(state_meta).values(key=_work_id(session_id), **values)
            conn.execute(stmt.on_conflict_do_update(index_elements=[state_meta.c.key], set_=values))

        await self._write(session_id, write)

    async def reset_conversation(
        self, session_id: str, *, notice: str, unreadable: TranscriptError | None = None,
    ) -> dict[str, Any]:
        """Commit a silent C-9 drop and its display-only divider in one write."""
        from core.agent_core.harness.context import compaction_payload, messages_tokens
        from core.agent_core.harness.projection import context_view
        from storage.agent_session_rows import is_bot_session

        def next_seq():
            with self._engine.connect() as conn:
                return _next_context_seq(conn, session_id)

        # Read before the view, whose own last row may not be the end: an input that is carried on is left out of it.
        end = unreadable.model_end if unreadable is not None else await asyncio.to_thread(next_seq)
        if unreadable is None:
            runtime = await self.load_for_preview(session_id)
            entries = runtime.entries
        else:
            # The exceptional write verifies settlement in its own snapshot.
            # No part of the discarded context is needed to build a reset.
            entries = ()

        def prepare():
            view = context_view(entries)
            return view, messages_tokens(view.messages), bool(open_tool_calls(entries))

        view, tokens_before, has_open_calls = await asyncio.to_thread(prepare)

        def work(conn: Connection) -> dict[str, Any]:
            session = conn.execute(
                select(agent_sessions.c.agent_backend, agent_sessions.c.agent_name).where(
                    agent_sessions.c.id == session_id, agent_sessions.c.status == "active",
                )
            ).one_or_none()
            if session is None or not is_bot_session(conn, session_id):
                return {"ok": False, "code": "session_reset_not_bot"}
            if session.agent_backend != CONTEXT_WRITER:
                return {"ok": False, "code": "session_reset_unsupported_backend"}
            seq = _next_context_seq(conn, session_id)
            if has_open_calls or seq != end:
                return {"ok": False, "code": "session_reset_busy"}
            reset_seq = view.reset.context_seq if view.reset is not None else 0
            if view.reset is not None and reset_seq == seq - 1:
                existing = _idle_reset_divider(conn, session_id, reset_event_id=view.reset.row_id)
                if existing is not None:
                    return {"ok": True, "changed": False, "message": existing, "topics": _divide_topics(conn, session_id, notice)}
            from storage import matters, message_revisions, person_stop, quota_continuations, quota_episode

            # A reset must not admit a prompt about the discarded conversation.
            wait = quota_continuations.pending(conn, session_id)
            if wait and (wait["state"] != "queued" or not delivery_store.retire_not_written(
                conn, session_id, wait["id"], reason="conversation_reset",
            )):
                return {"ok": False, "code": "session_reset_busy"}
            quota_episode.clear(conn, session_id)
            # A pending Stop pointer must not leak across a reset.
            person_stop.clear(conn, session_id)
            message_revisions.clear_head(conn, session_id)
            with matters.aside(conn, session_id):
                if matters.in_hand(conn, session_id):  # The line others see of it was made of that (``core.closing_slip``).
                    conn.exec_driver_sql("DELETE FROM session_who_lines WHERE session_id = ?", (session_id,))
                matters.session_ended(conn, session_id, how="reset")
            payload = compaction_payload(
                view, len(view.units), mode="dropped", reason="overflow", checkpoint="", state=(),
                earlier_record=None, tokens_before=tokens_before, threshold=0, window=0,
                summarizer=None, usage=None, reset_seq=seq,
            )
            message = _divider(conn, session_id, notice)
            self._append_event(
                conn, session_id, "compaction", _payload("compaction", payload), None,
                created_at=message["created_at"],
                origin=_TurnOrigin("avibe", None, None, session.agent_name, CONTEXT_WRITER),
            )
            from storage.session_digest import invalidate
            invalidate(conn, session_id)
            return {"ok": True, "changed": True, "message": message, "topics": _divide_topics(conn, session_id, notice)}

        if unreadable is not None:
            from storage.unreadable_reset import commit_reset

            failed = unreadable.model_row
            if end is None or failed is None:
                return {"ok": False, "code": "session_reset_busy"}
            return await self._serialized(session_id, lambda: asyncio.to_thread(
                commit_reset, self._engine, session_id, end, failed, work,
            ))
        return await self._write(session_id, work)

    async def append_audit(
        self, session_id: str, kind: AuditKind, payload: Mapping[str, Any], *, agent_name: Optional[str] = None,
        turn_id: Optional[str] = None,
    ) -> str:
        """A non-context audit row (C-9 ``ModelAttempt`` or C-10 ``ForkTurn``); its id. Never loaded as context."""
        if kind not in _AUDIT_EVENT_TYPE:
            raise ValueError(f"not an audit kind: {kind!r}")
        audit = dict(payload)
        if kind == "fork_turn":
            # The loop keeps the side conversation in memory. Recovery and
            # diagnostics need only the outcome, cache and checkpoint facts.
            audit.pop("messages", None)
        data = _canonical(audit, f"{kind} audit")

        def work(conn: Connection) -> str:
            origin = _turn_origin(conn, session_id, agent_name, turn_id)
            row = agent_events_service.append(
                conn,
                scope_id=origin.scope_id,
                session_id=session_id,
                platform=origin.platform,
                event_type=_AUDIT_EVENT_TYPE[kind],
                content=session_cache.compact_payload(conn, session_id, data),
                metadata=({"checkpoint_lengths": data["checkpoint_lengths"]}
                          if kind == "fork_turn" and "checkpoint_lengths" in data else None),
                agent_name=origin.agent_name,
                backend=origin.backend,
                turn_id=origin.turn_id,
                visibility=AUDIT_VISIBILITY,
                source="agent",
            )
            return row["id"]

        return await self._write(session_id, work)

    # --- implementation -------------------------------------------------------

    async def _write(self, session_id: str, work: Callable[[Connection], _T], *, images=None) -> _T:
        async def land():
            if images is not None:
                await _prepare_images(*images)

            def commit(conn):
                reserve_write_lock(conn)
                rehydrate(conn, session_id, ancestry=True, reserved=True)
                return work(conn)

            wait = self._turn_waits.get(session_id)
            if wait is None:
                return await asyncio.to_thread(self._commit, commit)

            deadline = monotonic() + 120
            delay = 0.05
            while True:
                result, busy = await asyncio.to_thread(self._try_commit, commit)
                if busy is None:
                    return result
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise busy
                # No connection or worker is held here. Only the Session's
                # own next write queues behind us, never a different Session.
                await wait(min(delay, remaining))
                if monotonic() >= deadline:
                    raise busy
                delay = min(delay * 2, 0.5)

        return await self._serialized(session_id, land)

    async def _serialized(self, session_id: str, land: Callable[[], Awaitable[_T]]) -> _T:
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            commit = asyncio.ensure_future(land())
            try:
                return await asyncio.shield(commit)
            except asyncio.CancelledError:
                await _settle(commit)
                raise

    def _try_commit(self, work: Callable[[Connection], _T]) -> tuple[_T | None, Exception | None]:
        # Restore the pooled connection *outside* the retry boundary. A failure
        # there must never replay a transaction that already committed.
        with track_read_op("transcript_mutate"), self._engine.connect() as conn, _capped_busy_timeout(conn, 0):
            try:
                with conn.begin():
                    return work(conn), None
            except Exception as exc:
                if not _is_sqlite_busy(exc):
                    raise
                return None, exc

    def _commit(self, work: Callable[[Connection], _T]) -> _T:
        def attempt() -> _T:
            with track_read_op("transcript_mutate"), self._engine.begin() as conn:
                return work(conn)

        return retry_sqlite_write(attempt)

    def _append_event(
        self,
        conn: Connection,
        session_id: str,
        kind: EntryKind,
        payload: dict[str, Any],
        message: Optional[ToolResultMessage],
        agent_name: Optional[str] = None,
        turn_id: Optional[str] = None,
        *,
        created_at: str | None = None,
        origin: _TurnOrigin | None = None,
        prepared: dict | None = None,
    ) -> ContextEntry:
        origin = origin or _turn_origin(conn, session_id, agent_name, turn_id)
        seq = _next_context_seq(conn, session_id)
        hosted_media = _register_images(conn, origin.scope_id, session_id, prepared) if prepared else {}
        row = agent_events_service.append(
            conn,
            scope_id=origin.scope_id,
            session_id=session_id,
            platform=origin.platform,
            event_type=_EVENT_TYPE_BY_KIND[kind],
            content={k: v for k, v in payload.items() if k != "carry_projection"} if kind == "compaction" else payload,
            metadata=({"carry_projection": payload["carry_projection"]} if kind == "compaction" and "carry_projection" in payload
                      else {"hosted_media": hosted_media} if hosted_media else None),
            agent_name=origin.agent_name,
            backend=origin.backend,
            turn_id=origin.turn_id,
            visibility=CONTEXT_VISIBILITY,
            source="agent",
            context_seq=seq,
            created_at=created_at,
        )
        if kind == "compaction":
            _record_digest(conn, session_id, row["id"], row["created_at"], payload)
            discard_checkpoint_work(conn, session_id)
        return ContextEntry(
            session_id, seq, kind, row["id"], message=message, payload=payload, created_at=_epoch(row["created_at"])
        )

    def _load(self, session_id: str, *, turn_id: Optional[str] = None) -> list[ContextEntry]:
        with self._engine.begin() as conn, _history(conn, session_id, local=turn_id is not None):
            if turn_id is not None:
                return _turn_context_entries(conn, session_id, turn_id)
            return _context_entries(conn, session_id)

async def _settle(task: asyncio.Future[Any]) -> None:
    """Wait for ``task`` to finish, whatever cancellations arrive meanwhile."""
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            pass
    if not task.cancelled():
        # The cancelled caller does not see this outcome; retrieve it so a failed
        # commit is not reported as an unhandled task exception.
        task.exception()


# --- allocation and attribution ----------------------------------------------


async def _prepare_images(message: AssistantMessage | ToolResultMessage, prepared: dict) -> None:
    """Hold the Session order, never a SQLite writer, while probing generated images."""
    from core.folder_health import read_folder

    # WebFetchRecord shares the hosted envelope, not search/image fields.
    # Narrow before entering media registration so page results can commit.
    records: list[HostedRecord]
    if isinstance(message, AssistantMessage):
        records = [block.record for block in message.content if isinstance(block, HostedToolBlock)]
    elif message.hosted is not None and isinstance(message.hosted.record, HostedRecord):
        records = [message.hosted.record]
    else:
        return
    for image in (image for record in records for image in record.images or ()):
        try:
            info = await read_folder(Path(image.path).parent,
                                     lambda path=image.path: media_service.prepare_reply_file(path, 'image'))
        except (OSError, ValueError):
            continue  # Preserve the reply, never mint a capability without evidence.
        prepared[image.path] = info, image.mime


def _register_images(conn: Connection, scope_id: Optional[str], session_id: str, prepared: dict) -> dict[str, str]:
    """Register the exact media capabilities atomically with the owning row."""
    registered = {}
    for path, (info, mime) in prepared.items():
        registered[path] = media_service.register(
            conn,
            scope_id=scope_id,
            session_id=session_id,
            kind="image",
            source=media_service.AGENT_CONTEXT_SOURCE,
            local_path=info[0],
            content_type=mime,
            prepared=info,
        )
    return registered


def _own_bound(conn: Connection, session_id: str) -> Optional[int]:
    values = [
        conn.execute(
            select(func.max(table.c.context_seq)).where(
                table.c.session_id == session_id, table.c.context_seq.is_not(None)
            )
        ).scalar()
        for table in (messages, agent_events)
    ]
    return max((value for value in values if value is not None), default=None)


def _next_context_seq(conn: Connection, session_id: str) -> int:
    top = _own_bound(conn, session_id)
    if top is None:
        link = fork_link(conn, session_id)
        top = link[1] if link is not None else 0
    return top + 1


_STOP_WAITING_INPUT = text(
    "SELECT messages.id FROM message_deliveries INDEXED BY ix_message_deliveries_turn "
    "CROSS JOIN messages ON messages.id = message_deliveries.message_id "
    "WHERE message_deliveries.turn_id = :tid AND message_deliveries.state = 'accepted' "
    f"AND {VIBEY_RECOVERY_INPUT_PREDICATE} LIMIT 1"
)
# One settled context result per call instance, even when a provider reuses call IDs.
# Do not hydrate tool payloads or read Session history under the terminal writer.
_STOP_TOOLS = text(
    "SELECT (SELECT count(*) FROM messages INDEXED BY ix_messages_turn_id "
    "CROSS JOIN json_each(messages.content_json, '$.model.message.content') AS block "
    f"WHERE ({MESSAGE_TURN_ID_SQL}) = :tid AND messages.context_seq IS NOT NULL "
    "AND json_extract(block.value, '$.type') = 'tool_call') = "
    "(SELECT count(*) FROM agent_events INDEXED BY ix_agent_events_turn_sequence_id "
    "WHERE turn_id = :tid AND event_type = 'tool_result' AND context_seq IS NOT NULL)"
)


_LAST_BUBBLE = text(
    f"SELECT content_text, json_extract(metadata_json, '$.{UNFINISHED_KEY}') AS half FROM messages "
    "WHERE session_id = :sid AND type = 'interim' ORDER BY created_at DESC, id DESC LIMIT 1"
)
#: A Turn tries at most six times in a row; the answer before them says whether a search is still open.
_LAST_RESPONSES = text(
    f"SELECT id, {MESSAGE_TURN_ID_SQL} AS turn_id, json_extract(content_json, '$.model.message') AS message "
    "FROM messages INDEXED BY uq_messages_session_context_seq "
    "WHERE session_id = :sid AND context_seq IS NOT NULL AND author = 'agent' ORDER BY context_seq DESC LIMIT 8"
)


def append_shown_half(conn: Connection, turn: Mapping[str, Any]) -> bool:
    """The half answer a Turn ended on enters the context as the model's own, in the words the person was shown.

    The response that broke off stays out of every request, as before: it can end inside a tool call or a
    signature. This is a row of its own behind it, so nothing already sent changes. An input always follows it.
    """
    shown = conn.execute(_LAST_BUBBLE, {"sid": turn["session_id"]}).first()
    if shown is None or not isinstance(shown.half, str) or not (shown.content_text or "").strip():
        return False
    origin = None
    rows = conn.execute(_LAST_RESPONSES, {"sid": turn["session_id"]}).all()
    for row in rows:
        if row.turn_id != turn["id"]:
            break
        message = message_from_dict(json.loads(row.message))
        origin = message.origin if row.id == shown.half else origin
        if message.stop_reason not in _UNFINISHED_STOP_REASONS:
            if pending_hosted(message):
                return False  # A server search still open would take this row for its answer.
            break
    if origin is None:
        return False  # The bubble is an earlier Turn's.
    body = shown.content_text
    # Continuation already committed the earlier fragments. A stitched unfinished bubble
    # carries the last response's ID so only the newly displayed suffix enters history.
    prefix = continuation_prefix(conn, turn["session_id"], turn["id"]).lstrip()
    if prefix:
        if not body.startswith(prefix):
            return False
        body = body[len(prefix):]
    if not body.strip():
        return False
    _append_terminal_half(conn, turn["session_id"], turn["id"], turn["terminal_at"], origin, body)
    return True


def _append_terminal_half(conn: Connection, session_id: str, turn_id: str, at: str, origin: Origin, body: str) -> None:
    row_id = f"half:{turn_id}"
    if conn.scalar(select(messages.c.id).where(messages.c.id == row_id)) is None:
        _append_half_copy(conn, session_id, turn_id, row_id, at, origin, body)


def _append_half_copy(
    conn: Connection, session_id: str, turn_id: str, row_id: str, at: str, origin: Origin, body: str,
) -> None:
    half = AssistantMessage((TextBlock(text=body),), origin, "stop")
    conn.execute(messages.insert().values(
        id=row_id, session_id=session_id, platform="avibe", author="agent", source="agent",
        type="assistant", content_json=json.dumps({"model": {"version": PAYLOAD_VERSION, "message": message_to_dict(half)}}),
        # The chat already shows these words. This copy is context, not a new response of the Turn.
        metadata_json=json.dumps({TRANSCRIPT_COPY_KEY: "interim", "half_of_turn": turn_id}),
        created_at=at, updated_at=at, read_at=at, context_seq=_next_context_seq(conn, session_id),
    ))


def append_stop_fact(conn: Connection, turn: Mapping[str, Any], model_text: str, *, tools_settled: bool = False) -> bool:
    """Commit only after the Turn owns all its inputs and every call has a result.

    Reuse the hidden, UserMessage-compatible type old readers understand.
    This is a system-authored Harness fact, not a Harness Turn opener.
    """
    sid, tid, at = turn["session_id"], turn["id"], turn["terminal_at"]
    mid = f"stop:{tid}"
    if conn.scalar(select(messages.c.id).where(messages.c.id == mid)):
        return True
    if delivery_store.turn_has_unresolved_steer(conn, tid):
        return False
    if conn.scalar(_STOP_WAITING_INPUT, {"tid": tid}):
        return False
    # T2 reconciles the Session's actual calls, including results recorded
    # outside their original Turn. Its proof supersedes the cheap count.
    if not tools_settled and not conn.scalar(_STOP_TOOLS, {"tid": tid}):
        return False
    model = {"version": PAYLOAD_VERSION, "message": message_to_dict(UserMessage((TextBlock(text=model_text),)))}
    conn.execute(messages.insert().values(
        id=mid, session_id=sid, platform="avibe", author="system", source="harness", type="agent_initiated",
        content_json=json.dumps({"model": model}), metadata_json=json.dumps({"stopped_turn_id": tid}),
        created_at=at, updated_at=at, context_seq=_next_context_seq(conn, sid),
    ))
    return True


def _turn_origin(
    conn: Connection, session_id: str, agent_name: Optional[str] = None, turn_id: Optional[str] = None
) -> _TurnOrigin:
    """Where an inserted row belongs, and the Agent that wrote it.

    ``agent_name`` is the running Turn's Agent (its request snapshot): the Session's
    selected Agent may change mid-Turn, so the Session row is only the fallback for a
    write outside a Turn (startup recovery). ``turn_id`` is explicit for live writes:
    a transcript-only retry owns a new Turn without consuming another input.
    """
    session = conn.execute(
        select(agent_sessions.c.agent_name).where(agent_sessions.c.id == session_id)
    ).first()
    if session is None:
        raise TranscriptError(f"Session {session_id} does not exist")
    if turn_id is not None:
        initial = conn.execute(
            select(messages.c.id, messages.c.platform, messages.c.scope_id)
            .select_from(
                session_turns.join(message_deliveries, message_deliveries.c.id == session_turns.c.initial_delivery_id)
                .join(messages, messages.c.id == message_deliveries.c.message_id)
            )
            .where(session_turns.c.id == turn_id, session_turns.c.session_id == session_id)
        ).first()
        if initial is None:
            raise TranscriptError(f"Turn {turn_id} has no accepted input in Session {session_id}")
        return _TurnOrigin(initial.platform, initial.scope_id, turn_id, agent_name or session.agent_name, CONTEXT_WRITER,
                           initial.id.startswith(delivery_store.TOPIC_INPUT))
    latest = conn.execute(
        select(messages.c.id, messages.c.platform, messages.c.scope_id)
        .where(
            messages.c.session_id == session_id,
            messages.c.context_seq.is_not(None),
            messages.c.type.in_(INPUT_TYPES), messages_service.exclude_context_facts(messages.c.id),
        )
        .order_by(messages.c.context_seq.desc())
        .limit(1)
    ).first()
    if latest is None:
        # A fork settles the calls it inherited open (T2) before it consumes its first
        # input: those rows belong to the Session's own scope, outside any Turn.
        home = (
            conn.execute(
                select(scopes.c.id, scopes.c.platform)
                .select_from(agent_sessions.join(scopes, scopes.c.id == agent_sessions.c.scope_id))
                .where(agent_sessions.c.id == session_id)
            ).first()
            if fork_link(conn, session_id) is not None
            else None
        )
        if home is None:
            raise TranscriptError(f"Session {session_id} has consumed no input; a context row answers a Turn")
        return _TurnOrigin(home.platform, home.id, None, agent_name or session.agent_name, CONTEXT_WRITER)
    platform, scope_id = latest.platform, latest.scope_id
    turn_id = conn.execute(
        select(message_deliveries.c.turn_id)
        .where(
            message_deliveries.c.session_id == session_id,
            message_deliveries.c.state == "accepted",
            message_deliveries.c.message_id == latest.id,
        )
        .limit(1)
    ).scalar()
    if turn_id is not None:
        initial = conn.execute(
            select(messages.c.platform, messages.c.scope_id)
            .select_from(
                session_turns.join(
                    message_deliveries, message_deliveries.c.id == session_turns.c.initial_delivery_id
                ).join(messages, messages.c.id == message_deliveries.c.message_id)
            )
            .where(session_turns.c.id == turn_id)
        ).first()
        if initial is not None:
            platform, scope_id = initial.platform, initial.scope_id
    return _TurnOrigin(platform, scope_id, turn_id, agent_name or session.agent_name, CONTEXT_WRITER)


# --- fork ancestry -------------------------------------------------------------


def resolve_fork_point(
    conn: Connection, source_session_id: str, *, as_of: Optional[int] = None, self_fork: bool = False
) -> int:
    """The fork point of a new fork of ``source_session_id`` (C-10 ``fork.md`` section 2), in the caller's transaction.

    A user's fork: the end of the previous ended Turn, so a live Turn's input, calls, and responses never reach the
    child. ``self_fork``, the Agent's own fork from inside its live Turn: the largest settled point, which keeps that
    Turn's input and finished steps and stops before the open call running the fork. ``as_of``: a point a system
    mechanism names, which must be in range and settled (``ForkPointError`` otherwise). Decided from committed rows
    and the live Turn's first input, never a clock. The reservation persists the result as the child's
    ``fork_source_context_seq``.
    """
    entries = _context_entries(conn, source_session_id)
    if as_of is not None:
        if any(row.kind == "context_return" and as_of < row.context_seq for row in entries):
            raise ForkPointError("out_of_range", "fork point precedes the active version")
        return fork_point(entries, as_of).as_of
    unended = None if self_fork else _unended_input_seq(conn, source_session_id, entries)
    return latest_cut(entries, unended_input_seq=unended)


@track_read_op("turn_history")
def _unended_input_seq(conn: Connection, session_id: str, entries: Sequence[ContextEntry]) -> Optional[int]:
    """The first input of the earliest unfinished Turn (C-10 ``fork.md`` section 2).

    A Turn is unfinished while it is live, while it holds a call without a result (T2), or while an input it
    accepted is not yet in the context (T3). A Turn's first input is the row its initial Delivery names; Turns run
    one at a time and each writes its rows after that input, so the Turn owning an open call is the latest one whose
    input precedes the call. A Turn whose first input is not consumed has no row in the context yet.
    """
    turns = conn.execute(
        select(session_turns.c.id, session_turns.c.state, messages.c.context_seq)
        .select_from(session_turns.join(messages, messages.c.id == session_turns.c.initial_delivery_id))
        .where(session_turns.c.session_id == session_id, messages.c.session_id == session_id)
    ).all()
    awaiting_input = set(
        conn.execute(
            text(
                "select message_deliveries.turn_id from messages "
                "cross join message_deliveries on message_deliveries.message_id = messages.id "
                f"where {VIBEY_RECOVERY_INPUT_PREDICATE} "
                "and messages.session_id = :session_id and message_deliveries.state = 'accepted'"
            ),
            {"session_id": session_id},
        ).scalars()
    )
    floor = next((row.context_seq for row in reversed(entries) if row.kind == "context_return"), 0)
    inputs = sorted(seq for _, _, seq in turns if seq is not None and seq > floor)
    candidates = [
        seq
        for turn_id, state, seq in turns
        if seq is not None and seq > floor and (state in TURN_OWNER_STATES or turn_id in awaiting_input)
    ]
    open_calls = open_tool_calls(entries)
    if open_calls:
        first_open = min(owner.context_seq for owner, _ in open_calls)
        owner_input = max((seq for seq in inputs if seq <= first_open), default=None)
        candidates.append(owner_input if owner_input is not None else first_open)
    return min(candidates, default=None)


def _call_result_query(session_id: str, response_seq: int, tool_call_id: str):
    return (
        select(
            agent_events.c.id,
            agent_events.c.session_id,
            agent_events.c.context_seq,
            agent_events.c.content_json,
            agent_events.c.created_at,
            agent_events.c.event_type,
            agent_events.c.visibility,
        )
        .select_from(agent_events)
        .where(
            agent_events.c.session_id == session_id,
            agent_events.c.event_type == _EVENT_TYPE_BY_KIND["tool_result"],
            agent_events.c.visibility == CONTEXT_VISIBILITY,
            agent_events.c.context_seq > response_seq,
            func.json_extract(agent_events.c.content_json, "$.message.tool_call_id") == tool_call_id,
        )
        .order_by(agent_events.c.context_seq)
        .limit(1)
    )


def _settled_result(conn: Connection, session_id: str, tool_call_id: str) -> Optional[ContextEntry]:
    """The result already committed for the latest call instance with this id in the Session's context.

    The call instance is the last response in the context (own rows and the inherited
    prefix) that carries a tool call with this id; its result is the first
    ``tool_result`` for the id after that response, in context order.
    """
    with conn.begin_nested():
        chain = _ancestry(conn, session_id)
        boundary = latest_return(conn, chain)
        # A return has no open calls. A fresh settlement can only be for a
        # suffix response; a reused call id must never find an abandoned result.
        floor = boundary.seq if boundary else 0
        owner_seq: Optional[int] = None
        # _ancestry is child first. _next_context_seq starts each child above
        # its fork bound, so the first hit owns the newest visible instance.
        for member, bound in chain:
            if bound is not None and bound <= floor:
                break
            upper = "AND m.context_seq <= :bound " if bound is not None else ""
            query = (
                "SELECT m.context_seq FROM messages AS m "
                f"WHERE m.session_id = :member AND m.context_seq > :floor {upper}"
                "AND CASE WHEN json_valid(m.content_json) THEN json_type(m.content_json, '$.model.message.content') END = 'array' "
                "AND EXISTS (SELECT 1 FROM json_each(m.content_json, '$.model.message.content') AS block "
                "WHERE block.type = 'object' AND json_extract(block.value, '$.type') = 'tool_call' "
                "AND json_extract(block.value, '$.id') = :call_id) "
                "ORDER BY m.context_seq DESC LIMIT 1"
            )
            owner_seq = conn.execute(
                text(query), {"member": member, "call_id": tool_call_id, "bound": bound, "floor": floor}
            ).scalar()
            if owner_seq is not None:
                break
        if owner_seq is None:
            return None
        first = None
        for member, bound in reversed(chain):
            if bound is not None and bound <= owner_seq:
                continue
            stmt = _call_result_query(member, owner_seq, tool_call_id)
            if bound is not None:
                stmt = stmt.where(agent_events.c.context_seq <= bound)
            first = conn.execute(stmt).mappings().first()
            if first is not None:
                break
        if first is None:
            return None
        hydrated = hydrate_tool_result(conn, first["content_json"])
    if hydrated is not first["content_json"]:
        first = {**first, "content_json": hydrated}
    return _event_entry(first["session_id"], first)


def _divider(conn: Connection, room: str, notice: str, **facts: Any) -> dict[str, Any]:
    return messages_service.append(
        conn, scope_id=None, session_id=room, platform="avibe", author="system",
        message_type="notify", text=notice, metadata={"event": "conversation_reset", **facts},
    )


def last_line(conn: Connection, topic: str) -> dict[str, Any] | None:
    """What stands last in a topic."""
    last = conn.scalar(select(messages.c.id).where(messages.c.session_id == topic, messages_service._in_chat(messages)).order_by(
        messages_service.transcript_order_value(messages).desc(), messages.c.id.desc()).limit(1))
    return messages_service.get_message(conn, last, session_id=topic) if last else None


def _divide_topics(conn: Connection, session_id: str, notice: str) -> list[tuple[dict[str, Any], bool]]:
    """The dividing line of each of the partner's topics, and whether it is new: nothing said since needs no second."""
    from storage import message_revisions, rooms

    lines = []
    for topic in rooms.topics_of(conn, session_id):
        message_revisions.clear_head(conn, topic)  # Forgotten words are not the partner's to change any more.
        line = last_line(conn, topic)
        known = line is not None and line["metadata"].get("event") == "conversation_reset"
        lines.append((line if known else _divider(conn, topic, notice), not known))
    return lines


def _idle_reset_divider(conn: Connection, session_id: str, *, reset_event_id: str) -> dict[str, Any] | None:
    """Return the divider for a still-empty cut, including cuts written by older clients."""
    # Reset writes the divider and checkpoint with exactly the same timestamp.
    reset_at = conn.execute(select(agent_events.c.created_at).where(
        agent_events.c.id == reset_event_id,
    )).scalar_one_or_none()
    if reset_at is None:
        return None

    # A context sequence alone misses queued and not-yet-consumed inputs, failed
    # Turns before dispatch, and events outside the model transcript. These
    # probes run under the cut's write reservation, not against a prior snapshot.
    activity = (
        select(message_deliveries.c.id).where(
            message_deliveries.c.session_id == session_id,
            message_deliveries.c.state.in_((*CLAIMABLE_QUEUE_STATES, *FENCE_STATES)),
        ),
        select(session_turns.c.id).where(
            session_turns.c.session_id == session_id, session_turns.c.created_at >= reset_at,
        ),
        select(agent_events.c.id).where(
            agent_events.c.session_id == session_id, agent_events.c.created_at >= reset_at,
            agent_events.c.id != reset_event_id,
        ),
        select(messages.c.id).where(
            messages.c.session_id == session_id, messages.c.created_at >= reset_at,
            messages.c.type.in_((*INPUT_TYPES, *RESPONSE_TYPES)),
        ),
    )
    if any(conn.execute(query.limit(1)).scalar_one_or_none() is not None for query in activity):
        return None

    divider_id = conn.execute(select(messages.c.id).where(
        messages.c.session_id == session_id, messages.c.type == "notify", messages.c.author == "system",
        messages.c.created_at == reset_at,
    ).order_by(messages.c.id.desc()).limit(1)).scalar_one_or_none()
    divider = messages_service.get_message(conn, divider_id, session_id=session_id) if divider_id else None
    return divider if divider and divider["metadata"].get("event") == "conversation_reset" else None


def has_call_instance_result(
    conn: Connection, owner_session_id: str, response_seq: int, tool_call_id: str
) -> bool:
    """J5 fail-closed check: require a valid version-1 result row and existing archive blob without hydrating data."""
    stmt = _call_result_query(owner_session_id, response_seq, tool_call_id).with_only_columns(
        func.json_type(agent_events.c.content_json, "$.version"),
        func.json_extract(agent_events.c.content_json, "$.version"),
        func.json_extract(agent_events.c.content_json, "$.message.role"),
        func.json_type(agent_events.c.content_json, f"$.{BLOB_REF_KEY}"),
        func.json_extract(agent_events.c.content_json, f"$.{BLOB_REF_KEY}"),
    )
    row = conn.execute(stmt).first()
    if row is None:
        return False
    version_type, version, role, ref_type, blob_ref = row
    if version_type != "integer" or version != 1 or role != "tool_result":
        return False
    if ref_type is None:
        return True
    if ref_type != "text" or not isinstance(blob_ref, str) or not blob_ref:
        return False
    return (
        conn.execute(
            select(literal(1)).select_from(payload_blobs).where(payload_blobs.c.sha256 == blob_ref).limit(1)
        ).first()
        is not None
    )


def call_instance_result(
    conn: Connection, owner_session_id: str, response_seq: int, tool_call_id: str
) -> Optional[ContextEntry]:
    """The result its owner committed for a call instance, if it has one.

    A call's identity is its instance: the response that carries it
    (``owner_session_id`` at ``response_seq``) plus its id, because providers may
    reuse ids. Its result is the first ``tool_result`` for that id after the
    response in the owner's own rows, in context order: every call is settled
    before the next model call, so a later reuse of the id comes after it. A fork
    anchored between a response and its tool results inherits those calls open
    and settles them with this result instead of re-deriving it from job state
    that J5 may since have pruned; J5 keeps a job's files until it exists.
    """
    with conn.begin_nested():
        row = conn.execute(_call_result_query(owner_session_id, response_seq, tool_call_id)).mappings().first()
        if row is None:
            return None
        hydrated = hydrate_tool_result(conn, row["content_json"])
    if hydrated is not row["content_json"]:
        row = {**row, "content_json": hydrated}
    return _event_entry(row["session_id"], row)


_RECOVERY_TURN_INDEX = "ix_agent_events_turn_sequence_id"


def _recovered_watch_query(session_id: str, turn_id: str, *, pinned: bool = True):
    from core.agent_core.agent.recovery import RECOVERED

    # The session/type/seq index avoids a sort by visiting the entire Session.
    # Sort only this Turn's matching results instead.
    hint = f" INDEXED BY {_RECOVERY_TURN_INDEX}" if pinned else ""
    return text(
        f"SELECT content_json FROM agent_events{hint} WHERE session_id=:sid AND turn_id=:tid "
        "AND event_type=:kind AND visibility=:visibility AND json_extract(content_json,:recovered)=1 "
        "AND json_extract(content_json,'$.details.watch_id') IS NOT NULL ORDER BY context_seq"
    ).bindparams(sid=session_id, tid=turn_id, kind=_EVENT_TYPE_BY_KIND["tool_result"],
                 visibility=CONTEXT_VISIBILITY, recovered=f"$.details.{RECOVERED}")


@track_read_op("turn_history")
def recovered_watch_ids(conn: Connection, session_id: str, turn_id: str) -> list[str]:
    """The Watches recovery handed a Turn's open calls to (``recovery.md`` T2), in context order.

    Only results T2 committed count: a call the Turn handed over itself (``watch: true``,
    the foreground window) was already reported to the model, so it is not work the
    Turn lost.
    """
    def read(*, pinned: bool) -> list[str]:
        rows = conn.execute(_recovered_watch_query(session_id, turn_id, pinned=pinned)).scalars()
        return [str(json.loads(raw)["details"]["watch_id"]) for raw in rows]

    with try_read_index(_RECOVERY_TURN_INDEX):
        return read(pinned=True)
    return read(pinned=False)


# A response that stopped this way is never final: the loop commits the partial a failed
# stream carried with ``final=False`` (``Agent._commit_model_message``).
_UNFINISHED_STOP_REASONS = frozenset({"error", "aborted"})


@dataclass(frozen=True)
class CommittedResponse:
    """A response row in a Session's own context: the facts restart recovery reads."""

    row_id: str
    context_seq: int
    message_type: str
    turn_id: Optional[str]
    text: str
    has_tool_calls: bool
    stop_reason: str
    agent_name: Optional[str] = None
    refusal_pending: bool = False
    refusal_quiet: bool = False
    refusal_notice: RefusalNotice | None = None


def _refusal_notice(metadata: Mapping[str, Any]) -> RefusalNotice | None:
    value = metadata.get("refusal_notice")
    if not isinstance(value, dict):
        return None
    provider, who = value.get("provider"), value.get("who")
    mid, plural = value.get("message_id"), value.get("plural")
    if (isinstance(provider, str) and isinstance(mid, str) and mid and type(plural) is bool
            and (who is None or isinstance(who, str))):
        return RefusalNotice(provider, who, mid, plural)
    return None


def last_response(conn: Connection, session_id: str, *, before: Optional[int] = None) -> Optional[CommittedResponse]:
    """The last model response the Session's own rows committed, by one bounded index read."""
    place = messages.c.context_seq
    row = conn.execute(
        select(
            messages.c.id,
            messages.c.context_seq,
            messages.c.type,
            messages.c.content_text,
            messages.c.content_json,
            messages.c.metadata_json,
            messages.c.author_name,
        )
        .where(
            messages.c.session_id == session_id,
            place.is_not(None) if before is None else place < before,
            messages.c.type.in_(RESPONSE_TYPES),
        )
        .order_by(messages.c.context_seq.desc())
        .limit(1)
    ).mappings().first()
    if row is None:
        return None
    try:
        model_message = json.loads(row["content_json"] or "{}")["model"]["message"]
        blocks, stop_reason = model_message["content"], str(model_message.get("stop_reason") or "")
    except (TypeError, ValueError, KeyError, AttributeError):
        blocks, stop_reason = [], ""
    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    turn_id = metadata.get("turn_id")
    decision = metadata.get("refusal_recovery")
    notice = _refusal_notice(metadata)
    return CommittedResponse(
        row_id=str(row["id"]),
        context_seq=int(row["context_seq"]),
        message_type=str(row["type"]),
        turn_id=str(turn_id) if turn_id else None,
        text=str(row["content_text"] or ""),
        has_tool_calls=any(
            isinstance(block, dict) and block.get("type") == "tool_call" for block in blocks or ()
        ),
        stop_reason=stop_reason,
        refusal_pending=(stop_reason == "refusal" and isinstance(decision, dict)
                         and decision.get("turn_id") == turn_id and bool(turn_id)),
        refusal_quiet=(stop_reason == "refusal" and notice is not None and bool(notice.who)
                       and metadata.get("refusal_quiet") is True),
        refusal_notice=notice,
        agent_name=str(row["author_name"]) if row["author_name"] else None,
    )


def committed_final(conn: Connection, session_id: str, turn_id: str) -> Optional[CommittedResponse]:
    """The final response ``turn_id`` committed, when the Turn's work ended with it.

    Read after T2 and T3, with the loop's finality rule (``Agent._commit_model_message``):
    a Turn has work left unless its last committed response has no tool calls, did not
    stop with ``error`` or ``aborted`` (the partial a failed stream commits), and no
    input follows it, in the context or still waiting to enter it (an accepted steer no
    run consumed). A reply a steer superseded is a ``result`` like a final, and that
    steer is what follows it. Every read is bounded by the Session's context tail or by
    the Turn's own Deliveries.
    """
    from core.closing_slip import came_back

    def ends(response: Optional[CommittedResponse]) -> bool:
        return bool(
            response is not None
            and response.turn_id == turn_id
            and not response.refusal_pending
            and not response.has_tool_calls
            and response.stop_reason not in _UNFINISHED_STOP_REASONS
            # Released versions committed a reply pending input superseded as ``output``.
            and response.message_type != "output"
        )

    response = last_response(conn, session_id)
    # The line for words that nobody was told is no work. Where nothing came of it, the answer they stood in is the final.
    line = came_back(conn, session_id, turn_id)
    if line is not None and not (ends(response) and response.stop_reason in ("stop", "tool_use")):
        response = last_response(conn, session_id, before=line)
    if not ends(response):
        return None
    later_input = conn.execute(
        select(messages.c.id)
        .where(
            messages.c.session_id == session_id,
            messages.c.context_seq > response.context_seq,
            messages.c.type.in_(INPUT_TYPES), messages_service.exclude_context_facts(messages.c.id),
        )
        .limit(1)
    ).first()
    if later_input is not None and line is None:
        return None
    unconsumed = conn.execute(
        text(
            "select messages.id from message_deliveries "
            "indexed by ix_message_deliveries_turn "
            "cross join messages on messages.id = message_deliveries.message_id "
            "where message_deliveries.turn_id = :turn_id and message_deliveries.state = 'accepted' "
            f"and {VIBEY_RECOVERY_INPUT_PREDICATE} limit 1"
        ),
        {"turn_id": turn_id},
    ).first()
    return None if unconsumed is not None else response


def fork_link(conn: Connection, session_id: str) -> Optional[tuple[str, int]]:
    """``(source_session_id, anchor_seq)`` when the Session inherits a context."""
    raw = conn.execute(
        select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == session_id)
    ).scalar_one_or_none()
    try:
        metadata = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(metadata, dict):
        return None
    source = str(metadata.get("fork_source_session_id") or "").strip()
    anchor = metadata.get("fork_source_context_seq")
    if not source or anchor is None:
        return None
    if not isinstance(anchor, int) or isinstance(anchor, bool) or anchor < 0:
        raise TranscriptError(f"Session {session_id} has an invalid fork_source_context_seq: {anchor!r}")
    return source, anchor


def load_tail_open_tool_calls(
    conn: Connection,
    session_id: str,
) -> Optional[tuple[tuple[ContextEntry, ToolCallBlock], ...]]:
    """Bounded tail lookup of open tool calls on the latest response.

    Reads only the Session's latest response across its fork chain plus any
    trailing ``tool_result``/``compaction`` events after that response. Returns
    ``()`` when no response exists after a conversation reset, a non-empty tuple
    when the latest response has unmatched tool calls, or ``None`` when
    inconclusive (e.g. a ``context_return`` boundary, a response without tool
    calls, or all calls on the latest response already matched) so callers can
    fall back to the full runtime transcript read.
    """
    chain = _ancestry(conn, session_id)
    if latest_return(conn, chain) is not None:
        return None
    latest_member: Optional[str] = None
    latest_row: Optional[Mapping[str, Any]] = None
    for member, bound in chain:
        conditions = [
            messages.c.session_id == member,
            messages.c.context_seq.is_not(None),
            messages.c.type.in_(RESPONSE_TYPES),
        ]
        if bound is not None:
            conditions.append(messages.c.context_seq <= bound)
        row = conn.execute(
            select(
                messages.c.id,
                messages.c.context_seq,
                messages.c.content_json,
                messages.c.created_at,
                messages.c.type,
                messages.c.metadata_json,
            )
            .where(*conditions)
            .order_by(messages.c.context_seq.desc())
            .limit(1)
        ).mappings().first()
        if row is not None and (
            latest_row is None or int(row["context_seq"]) > int(latest_row["context_seq"])
        ):
            latest_member = member
            latest_row = row
    if latest_row is None or latest_member is None:
        return ()
    resp_seq = int(latest_row["context_seq"])
    # Check for any compaction/reset after the latest response.
    for member, bound in chain:
        conditions = [
            agent_events.c.session_id == member,
            agent_events.c.event_type == _EVENT_TYPE_BY_KIND["compaction"],
            agent_events.c.visibility == CONTEXT_VISIBILITY,
            agent_events.c.context_seq > resp_seq,
        ]
        if bound is not None:
            conditions.append(agent_events.c.context_seq <= bound)
        compactions = list(
            conn.execute(
                select(
                    agent_events.c.id,
                    agent_events.c.context_seq,
                    agent_events.c.content_json,
                    agent_events.c.created_at,
                    agent_events.c.event_type,
                    agent_events.c.visibility,
                    agent_events.c.metadata_json,
                )
                .where(*conditions)
                .order_by(agent_events.c.context_seq.desc())
            ).mappings()
        )
        if compactions:
            compactions = hydrate_event_rows(conn, compactions)
            for comp in compactions:
                entry = _event_entry(member, comp)
                if is_reset_payload(entry.context_seq, entry.payload):
                    return ()
                return None
    response_entry = _message_entry(latest_member, latest_row)
    if not isinstance(response_entry.message, AssistantMessage) or not response_entry.message.tool_calls:
        return None
    settled_ids: set[str] = set()
    for member, bound in chain:
        conditions = [
            agent_events.c.session_id == member,
            agent_events.c.event_type == "tool_result",
            agent_events.c.visibility == CONTEXT_VISIBILITY,
            agent_events.c.context_seq > resp_seq,
        ]
        if bound is not None:
            conditions.append(agent_events.c.context_seq <= bound)
        result_rows = list(
            conn.execute(
                select(
                    agent_events.c.id,
                    agent_events.c.context_seq,
                    agent_events.c.content_json,
                    agent_events.c.created_at,
                    agent_events.c.event_type,
                    agent_events.c.visibility,
                    agent_events.c.metadata_json,
                ).where(*conditions)
            ).mappings()
        )
        if result_rows:
            result_rows = hydrate_event_rows(conn, result_rows)
            for result_row in result_rows:
                event_entry = _event_entry(member, result_row)
                if isinstance(event_entry.message, ToolResultMessage):
                    settled_ids.add(event_entry.message.tool_call_id)
    unmatched = tuple(
        (response_entry, call)
        for call in response_entry.message.tool_calls
        if call.id not in settled_ids
    )
    return unmatched if unmatched else None


def _history(conn, session_id, *, resume=False, local=False):
    # A preview has no right to bring anything back. Pin the parent links
    # before selecting the generations; a resume owns the writer instead.
    if resume:
        rehydrate(conn, session_id, ancestry=True)
    if not conn.connection.dbapi_connection.in_transaction:
        conn.exec_driver_sql('BEGIN')
    sessions = [session_id] if local or resume else [sid for sid, _ in _ancestry(conn, session_id)]
    return projection(conn, sessions)


def _ancestry(conn: Connection, session_id: str) -> list[tuple[str, Optional[int]]]:
    """The Session and its fork sources, each with its ``context_seq`` upper bound."""
    chain: list[tuple[str, Optional[int]]] = [(session_id, None)]
    seen = {session_id}
    member, bound = session_id, None
    while (link := fork_link(conn, member)) is not None:
        source_id, anchor_seq = link
        if source_id in seen:
            raise TranscriptError(f"fork ancestry of Session {session_id} loops back to {source_id}")
        bound = anchor_seq if bound is None else min(bound, anchor_seq)
        chain.append((source_id, bound))
        seen.add(source_id)
        member = source_id
    return chain


# --- reading rows --------------------------------------------------------------


def _context_entries(conn: Connection, session_id: str) -> list[ContextEntry]:
    """The Session's context rows and its fork ancestry's, in ``context_seq`` order, read on ``conn``."""
    from storage.context_boundary import base_rows

    chain = _ancestry(conn, session_id)
    boundary = latest_return(conn, chain)
    entries = list(base_rows(conn, chain, boundary).values()) if boundary else []
    for member, bound in chain:
        entries.extend(_context_rows(conn, member, bound, after=boundary.seq if boundary else None))
    entries.sort(key=lambda entry: entry.context_seq)
    for previous, current in zip(entries, entries[1:]):
        if previous.context_seq == current.context_seq:
            raise TranscriptError(f"rows {previous.row_id} and {current.row_id} share context_seq {current.context_seq}")
    return entries


def _context_rows(conn: Connection, session_id: str, bound: Optional[int], *, after: int | None) -> list[ContextEntry]:
    entries: list[ContextEntry] = []
    for table, columns, to_entry in (
        (messages, (messages.c.type, messages.c.metadata_json), _message_entry),
        (agent_events, (agent_events.c.event_type, agent_events.c.visibility, agent_events.c.metadata_json), _event_entry),
    ):
        conditions = [table.c.session_id == session_id, table.c.context_seq.is_not(None)]
        if after is not None:
            conditions.append(table.c.context_seq > after)
        if bound is not None:
            conditions.append(table.c.context_seq <= bound)
        rows = list(
            conn.execute(
                select(table.c.id, table.c.context_seq, table.c.content_json, table.c.created_at, *columns).where(
                    *conditions
                )
            ).mappings()
        )
        if table is agent_events:
            rows = hydrate_event_rows(conn, rows)
        entries.extend(to_entry(session_id, row) for row in rows)
    return entries


@track_read_op("turn_history")
def _turn_context_entries(conn: Connection, session_id: str, turn_id: str) -> list[ContextEntry]:
    """Read one Turn through its owner indexes, without loading Session history or forks."""
    entries: list[ContextEntry] = []
    for table, index, owner, columns, to_entry in (
        ("messages", "ix_messages_turn_id", MESSAGE_TURN_ID_SQL, "type, metadata_json", _message_entry),
        ("agent_events", "ix_agent_events_turn_sequence_id", "turn_id", "event_type, visibility, metadata_json", _event_entry),
    ):
        query = text(
            f"SELECT id, context_seq, content_json, created_at, {columns} FROM {table} INDEXED BY {index} "
            f"WHERE session_id = :session_id AND context_seq IS NOT NULL AND ({owner}) = :turn_id"
            + (" AND type IN :response_types" if table == "messages" else "")
        )
        params: dict[str, Any] = {"session_id": session_id, "turn_id": turn_id}
        if table == "messages":
            query = query.bindparams(bindparam("response_types", expanding=True))
            params["response_types"] = RESPONSE_TYPES
        rows = list(conn.execute(query, params).mappings())
        if table == "agent_events":
            rows = hydrate_event_rows(conn, rows)
        entries.extend(to_entry(session_id, row) for row in rows)
    # Inputs are owned by Deliveries, not response metadata. Include accepted steers as barriers in this Turn.
    query = text(
        "SELECT messages.id, messages.context_seq, messages.content_json, messages.created_at, messages.type "
        "FROM message_deliveries INDEXED BY ix_message_deliveries_turn "
        "CROSS JOIN messages ON messages.id = message_deliveries.message_id "
        "WHERE message_deliveries.turn_id = :turn_id AND message_deliveries.state = 'accepted' "
        "AND messages.session_id = :session_id AND messages.context_seq IS NOT NULL AND messages.type IN :input_types"
    ).bindparams(bindparam("input_types", expanding=True))
    rows = conn.execute(query, {"session_id": session_id, "turn_id": turn_id, "input_types": INPUT_TYPES}).mappings()
    entries.extend(_message_entry(session_id, row) for row in rows)
    return sorted(entries, key=lambda row: row.context_seq)


def _with_response_metadata(message: AssistantMessage, metadata: Mapping[str, Any]) -> AssistantMessage:
    """Optional response facts never make an otherwise valid historical row unreadable."""
    changes: dict[str, Any] = {}
    if metadata.get("overflow_partial") is True:
        changes["error_kind"] = "overflow"
    if metadata.get("hosted_call_unretained") is True:
        changes["hosted_call_unretained"] = True
    for key in ("hosted_render_epoch", "hosted_render_rule"):
        value = metadata.get(key)
        if type(value) is int:
            changes[key] = value
    skipped = metadata.get("refusal_omitted")
    if isinstance(skipped, list) and all(isinstance(row, str) and row for row in skipped):
        changes["refusal_omitted"] = tuple(skipped)
        recovery = metadata.get("refusal_recovery")
        if skipped and message.stop_reason == "refusal" and isinstance(recovery, dict):
            turn, personal = recovery.get("turn_id"), recovery.get("personal")
            notice, platform = recovery.get("notice_id"), recovery.get("platform")
            if (isinstance(turn, str) and turn and turn == metadata.get("turn_id", turn)
                    and isinstance(personal, (list, tuple)) and all(isinstance(i, str) and i for i in personal)
                    and (notice is None or notice in skipped) and (platform is None or isinstance(platform, str))):
                changes["refusal_recovery"] = RefusalRecovery(turn, tuple(personal), notice, platform)
    omitted = metadata.get("hosted_render_omitted")
    if isinstance(omitted, list) and all(isinstance(row, str) and row for row in omitted):
        changes["hosted_render_omitted"] = tuple(omitted)
    return replace(message, **changes)


def _with_carry_facts(kind: str, payload: dict, metadata: Mapping[str, Any]) -> dict:
    """Decode optional row annotations into runtime facts, never into durable v1 JSON."""
    if kind == "input" and "carry_render" in metadata:
        return {**payload, "carry_render": metadata["carry_render"]}
    if "carry_projection" in metadata:
        stamp = metadata["carry_projection"]
        if kind == "response" and isinstance(payload.get("request"), dict):
            return {**payload, "request": {**payload["request"], "carry_projection": stamp}}
        if kind == "compaction":
            return {**payload, "carry_projection": stamp}
    return payload


def _input_facts(kind: str, metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Only admitted routing facts, never a header parsed from the input text."""
    if kind == "user":
        return {}
    facts: dict[str, Any] = {"input_type": kind}
    source = metadata.get("scheduled_provenance")
    platform = source.get("platform_specific") if isinstance(source, Mapping) else None
    origin = platform.get("im_origin") if isinstance(platform, Mapping) else None
    if isinstance(origin, Mapping):
        facts["im_origin"] = {key: origin[key] for key in (
            "platform", "sender_name", "sender_id", "role", "room", "channel_name", "number",
        ) if key in origin}
    return facts


def _message_entry(session_id: str, row: Mapping[str, Any]) -> ContextEntry:
    row_id = row["id"]
    if row["type"] in INPUT_TYPES:
        kind: EntryKind = "input"
        expected: type = UserMessage
    elif row["type"] in RESPONSE_TYPES:
        kind, expected = "response", AssistantMessage
    else:
        raise TranscriptError(f"context row {row_id} has message type {row['type']!r}")
    try:
        payload = _versioned(_json_object(row["content_json"], row_id).get("model"), row_id)
        message = _message(payload.get("message"), expected, row_id)
    except TranscriptError as exc:
        if 'session_id' in row and row['session_id'] == session_id:
            exc.model_row = ModelRowIdentity.identify(row)
        raise
    try:
        metadata = _json_object(row.get("metadata_json"), row_id)
    except TranscriptError:
        metadata = {}
    payload = _with_carry_facts(kind, payload, metadata)
    if kind == "input":
        payload = {**payload, **_input_facts(row["type"], metadata)}
    if isinstance(message, AssistantMessage):
        message = replace(_with_response_metadata(message, metadata), transcript_row_id=row_id)
    return ContextEntry(
        session_id, row["context_seq"], kind, row_id, message=message, payload=payload, created_at=_epoch(row["created_at"])
    )


def _event_entry(session_id: str, row: Mapping[str, Any]) -> ContextEntry:
    row_id = row["id"]
    kind = _KIND_BY_EVENT_TYPE.get(row["event_type"])
    if kind is None or row["visibility"] != CONTEXT_VISIBILITY:
        raise TranscriptError(f"context row {row_id} is a {row['visibility']} {row['event_type']!r} event")
    try:
        payload = _versioned(_json_object(row["content_json"], row_id), row_id)
        message = _message(payload.get("message"), ToolResultMessage, row_id) if kind == "tool_result" else None
    except TranscriptError as exc:
        if kind == 'tool_result' and row.get('session_id') == session_id:
            exc.model_row = ModelRowIdentity.identify(row)
        raise
    if kind == "compaction":
        try:
            metadata = _json_object(row.get("metadata_json"), row_id)
        except TranscriptError:
            metadata = {}
        payload = _with_carry_facts(kind, payload, metadata)
    return ContextEntry(
        session_id, row["context_seq"], kind, row_id, message=message, payload=payload, created_at=_epoch(row["created_at"])
    )


def _record_digest(
    conn: Connection, session_id: str, compaction_id: str, written_at: str, payload: Mapping[str, Any]
) -> None:
    """Keep the checkpoint's mind, memo, and now as the Session's digest, the memory other Sessions recall.

    A checkpoint that holds none of them (a drop that left them out, context.md section 8 c) leaves the previous
    digest: it is still the latest memory the Session wrote.
    """
    # Only a Vibey runtime appends a checkpoint, and it has the harness loaded; this module's other importers
    # (core.session_turns, restart resume) never write one and need not load it.
    from core.agent_core.harness.context import MemoItem, memo_text

    mind = _block(payload.get("mind"))
    memo = memo_text([MemoItem(**item) for item in payload["memo"]]) if payload.get("memo") else None
    now = _block(payload.get("checkpoint"))
    if not (mind or memo or now):
        return
    values = {"compaction_id": compaction_id, "updated_at": written_at, "mind": mind, "memo": memo, "now": now}
    conn.execute(
        sqlite_insert(session_digests)
        .values(session_id=session_id, **values)
        .on_conflict_do_update(index_elements=[session_digests.c.session_id], set_=values)
    )


def _block(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value.strip() else None


def _message(value: Any, expected: type, row_id: str) -> Any:
    try:
        message = message_from_dict(value)
    except (TypeError, ValueError) as exc:
        raise TranscriptError(f"context row {row_id}: {exc}") from exc
    if not isinstance(message, expected):
        raise TranscriptError(f"context row {row_id} holds a {message.role} message")
    return message


def _versioned(value: Any, row_id: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not _is_current_version(value):
        raise TranscriptError(f"context row {row_id} has no version {PAYLOAD_VERSION} payload")
    return value


def _is_current_version(payload: Mapping[str, Any]) -> bool:
    version = payload.get("version")
    return isinstance(version, int) and not isinstance(version, bool) and version == PAYLOAD_VERSION


def _json_object(raw: Any, row_id: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError) as exc:
        raise TranscriptError(f"row {row_id} holds invalid JSON") from exc
    if not isinstance(value, dict):
        raise TranscriptError(f"row {row_id} holds a JSON {type(value).__name__}, not an object")
    return value


def _canonical(value: dict[str, Any], what: str) -> dict[str, Any]:
    """A detached copy of ``value``, refused unless it reads back from a row unchanged.

    A tuple, a non-str key, NaN, or bytes would otherwise be coerced on the way
    to disk, and the context would no longer be what its writer committed.
    """
    require_json_value(value, what)
    return json.loads(json.dumps(value))


def _payload(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    if kind not in ("compaction", "context_edit", "agent_state", "replay_refusal"):
        raise ValueError(f"not a payload entry kind: {kind!r}")
    data = _canonical(dict(payload), f"{kind} payload")
    if not _is_current_version(data):
        raise ValueError(f"a {kind} payload needs version {PAYLOAD_VERSION}")
    return data


def _epoch(value: Any) -> Optional[float]:
    """A row's ``created_at`` (ISO 8601, UTC when it names no zone) as epoch seconds; None if it is not a time."""
    text_value = str(value or "").strip()
    if text_value.endswith("Z"):
        text_value = text_value[:-1] + "+00:00"
    try:
        instant = datetime.fromisoformat(text_value)
    except ValueError:
        return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.timestamp()
