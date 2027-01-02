from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Literal

from sqlalchemy import (
    Select,
    String,
    Text,
    and_,
    bindparam,
    func,
    literal,
    literal_column,
    or_,
    select,
    text,
    union,
    union_all,
    update,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, CursorResult
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.selectable import CompoundSelect, TextualSelect

from core.agent_core.ai.wire_json import utf8
from core.read_attribution import outside_read_family, track_read_op
from core.agent_input import HARNESS_SOURCE_FIELDS, RETRY_HARNESS_SOURCE, is_voice_input
from core.input_source import source_label
from core.delivery_target import normalize_message_kind
from storage.archive_writes import rehydrate
from storage import message_quotes, revision_replies, turn_speech
from storage.message_reactions import TICKED
from storage.optional_step import StepFailed, optional_step
from storage.rooms import TOPIC_INPUT, shown_id
from storage.delivery_states import (
    CLAIMABLE_QUEUE_STATES,
    FENCE_STATES,
    RUN_CANCEL_RETIRE_STATES,
    policy_for,
)
from storage.models import (
    DELIVERY_SESSION_ORDER_PREDICATE,
    MESSAGE_TURN_ID_SQL,
    agent_events,
    agent_runs,
    agent_sessions,
    message_deliveries,
    messages,
    session_turn_replies,
    session_turns,
    show_session_events,
    state_meta,
)


TURN_OWNER_STATES = ("starting", "active")
PARTNER_RESERVATION_HOLD = timedelta(seconds=10)
# Delivery states whose input may have reached the native Turn. ``steering``
# and ``reconciling_steer`` count: the adapter may already have written the
# prompt and returned an unknown acknowledgement. Only ``queued`` and
# ``pending_steer`` are definitively unwritten.
POSSIBLY_WRITTEN_DELIVERY_STATES = frozenset({"accepted", "steering", "reconciling_steer"})
UNWRITTEN_STEER_STATES = frozenset({"queued", "pending_steer"})
STEER_UNCONFIRMED = "steer_unconfirmed"
START_UNCONFIRMED = "start_unconfirmed"
FAILURE_RETRY_HISTORY_KIND = "backend_failure_retry"
WEB_PUSH_USER_KEY_METADATA = "_web_push_user_key"
# This entry sits inside the private resource_user_context envelope. Only the
# authenticated Web composer sets it; Harness and other callers cannot opt in.
WEB_BOT_CONVERSATION = "web_bot_conversation"
# The admission reason of a person's Web message steered into an ordinary Session by
# ``ui.steer_session_messages``; the steer reads it back from the Delivery's history.
STEER_SESSION_MESSAGES_REASON = "setting:steer_session_messages"


def web_bot_conversation_identity(row: Mapping[str, Any]) -> dict[str, Any] | None:
    payload = delivery_payload(dict(row)) if "metadata" not in row else row
    authority = (payload.get("metadata") or {}).get("resource_user_context")
    identity = authority.get(WEB_BOT_CONVERSATION) if isinstance(authority, dict) else None
    if not isinstance(identity, dict):
        return None
    if payload.get("author") == "user" and payload.get("source") == "user":
        return identity
    # Only a server-bound continuation of an already authorized Bot input
    # can inherit its classification. The native fence still checks the grant.
    if (payload.get("author") == payload.get("source") == "harness"
            and payload.get("author_name") == "quota_continuation"
            and any(event.get("kind") == "quota_continuation" and event.get("web_bot_input") is True
                    for event in _history(row.get("delivery_history_json"))["events"] if isinstance(event, dict))):
        return identity
    # A signed Web Retry can be a Harness-authored input or an older hidden
    # resume. Both require the server-written action binding.
    if (
        payload.get("author") == "harness" and payload.get("source") == "harness"
        and isinstance((binding := failure_retry_binding(dict(row))), dict)
        and binding.get("delivery_ids") == [row.get("id")]
        and is_vibey_retry_payload(payload)
    ):
        return identity
    return None
WEB_PUSH_USER_KEYS_METADATA = "_web_push_user_keys"
WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA = "_web_push_authorization_contexts"
VIBEY_RESUME_METADATA_KEY = "vibey_resume"
VIBEY_SOURCE_TURN_METADATA_KEY = "vibey_source_turn_id"


def is_vibey_resume_payload(payload: Mapping[str, Any]) -> bool:
    """Return whether a Delivery carries the server-owned Vibey resume marker."""
    metadata = payload.get("metadata")
    return bool(
        payload.get("type") == "agent_initiated"
        and payload.get("author") == "harness"
        and payload.get("source") == "harness"
        and isinstance(metadata, Mapping)
        and metadata.get(VIBEY_RESUME_METADATA_KEY) is True
    )


def is_vibey_retry_payload(payload: Mapping[str, Any]) -> bool:
    """Both the new retry input and a legacy transcript control are Vibey-only."""
    metadata = payload.get("metadata") or {}
    return is_vibey_resume_payload(payload) or bool(
        payload.get("type") == payload.get("author") == payload.get("source") == "harness"
        and payload.get("author_name") == RETRY_HARNESS_SOURCE and isinstance(metadata, Mapping)
        and metadata.get("retry_notice_id") and metadata.get(VIBEY_SOURCE_TURN_METADATA_KEY)
    )


def vibey_retry_source(payload: Mapping[str, Any]) -> str:
    if is_vibey_retry_payload(payload):
        source = payload["metadata"].get(VIBEY_SOURCE_TURN_METADATA_KEY)
        if isinstance(source, str):
            return source
    return ""


def legacy_admitted_user_id(metadata: object) -> str | None:
    """Read the author identity of a released pre-author_id delivery row."""
    value = metadata.get("_memory_user_id") if isinstance(metadata, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


_ACCEPTED_MESSAGE_KIND_KEY = "_delivery_message_kind"


def message_kind_from_metadata(metadata: object) -> str:
    """Translate persisted metadata into the core message vocabulary."""

    metadata = metadata if isinstance(metadata, dict) else {}
    if _ACCEPTED_MESSAGE_KIND_KEY in metadata:
        return normalize_message_kind(metadata[_ACCEPTED_MESSAGE_KIND_KEY])
    if metadata.get("quick_reply_for"):
        return "quick_reply"
    if any(
        metadata.get(key)
        for key in ("forwarded", "is_forwarded", "forward_origin", "forwarded_from")
    ):
        return "forwarded"
    if metadata.get("edited"):
        return "edited"
    if metadata.get("is_system") or metadata.get("system"):
        return "system"
    # Released GENERAL delivery rows need positive evidence of ordinary text;
    # a missing or malformed legacy marker must not grant human-input status.
    return "original" if metadata.get("_memory_ordinary_text") is True else "unknown"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def turn_now_iso() -> str:
    """Preserve the true order of Turn lifecycle boundaries."""

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_turn_id() -> str:
    return f"trn_{uuid.uuid4().hex}"


def new_delivery_id() -> str:
    return f"msg_{int(time.time() * 1_000_000):015x}{uuid.uuid4().hex[:8]}"


def new_attempt_id() -> str:
    return f"atm_{uuid.uuid4().hex}"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def native_dedupe_key(
    platform: str,
    native_message_id: str | None,
    *,
    scope_id: str | None = None,
) -> str | None:
    """Return the canonical live dedupe identity for a native submission."""

    native_id = str(native_message_id or "").strip()
    if not native_id:
        return None
    native_scope = str(scope_id or "").strip()
    if not native_scope:
        return f"{platform}:{native_id}"
    return f"{platform}:scope:{len(native_scope)}:{native_scope}:{native_id}"


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if not value:
        return {}
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _history(value: Any) -> dict[str, Any]:
    parsed = _json_object(value)
    events = parsed.get("events")
    return {
        "version": 1,
        "events": list(events) if isinstance(events, list) else [],
    }


def _append_history_value(value: Any, event: dict[str, Any]) -> str:
    history = _history(value)
    history["events"].append({"at": utc_now_iso(), **event})
    return _canonical_json(history)


def human_text(value: str) -> str:
    """Freeze a person's words before measuring, fingerprinting or storing them, never the surrounding payload."""
    return value if value.isascii() else utf8(value).decode()


def message_snapshot(
    *,
    scope_id: str | None,
    session_id: str,
    platform: str,
    author: str,
    source: str | None,
    message_type: str | None = None,
    text: str | None = None,
    content: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    author_id: str | None = None,
    author_name: str | None = None,
    native_message_id: str | None = None,
    parent_native_message_id: str | None = None,
    message_kind: str | None = None,
    read_at: str | None = None,
    room_id: str | None = None,
) -> dict[str, Any]:
    """Build the immutable Message candidate held before native acceptance."""

    body = dict(content or {})
    if text is not None:
        body.setdefault("text", text)
    resolved_type = message_type or ("user" if author == "user" else "assistant")
    if source == "harness" and author == "user" and resolved_type == "user":
        author = "harness"
        resolved_type = "harness"
    if source == "user":
        metadata = metadata_without_delegated_owner(metadata)
        metadata.pop("scheduled_provenance", None)
    # New input cannot stamp retired private identity fields. Existing queued
    # rows remain readable through legacy_admitted_user_id without migration.
    filtered_metadata = {
        key: value for key, value in (metadata or {}).items()
        if not str(key).startswith("_memory_")
    }
    return {
        "scope_id": scope_id,
        "session_id": session_id,
        "platform": platform,
        "author": author,
        "type": resolved_type,
        "author_id": author_id,
        "author_name": author_name,
        "source": source,
        "native_message_id": native_message_id,
        "parent_native_message_id": parent_native_message_id,
        "message_kind": normalize_message_kind(message_kind),
        "content_text": text if text is not None else body.get("text") or None,
        "content_json": _canonical_json(body),
        "metadata_json": _canonical_json(filtered_metadata),
        "read_at": read_at,
        # Absent in the main chat, so every released snapshot keeps its hash.
        **({"room_id": room_id} if room_id else {}),
    }


def _one(conn: Connection, query: Select[Any]) -> dict[str, Any] | None:
    row = conn.execute(query).mappings().first()
    return dict(row) if row else None


@outside_read_family("turn_get")
def get_turn(conn: Connection, turn_id: str) -> dict[str, Any] | None:
    return _one(conn, select(session_turns).where(session_turns.c.id == turn_id))


def forget_turn_fact(conn: Connection, turn_id: str, key: str) -> None:
    """Take back what a Turn was marked with at its start, where it turned out not to hold for it."""
    kept = session_turns.c.terminal_evidence_json
    conn.execute(update(session_turns).where(session_turns.c.id == turn_id).values(
        terminal_evidence_json=func.json_remove(kept, f"$.{key}")))


def save_quota_notice_evidence(conn: Connection, turn: dict[str, Any], evidence: dict[str, Any]) -> str:
    """Attach the mirror or settled alert under the same Turn writer, without a new lifecycle event."""
    saved = _canonical_json(evidence)
    written = conn.execute(update(session_turns).where(
        session_turns.c.id == turn["id"], session_turns.c.session_id == turn["session_id"],
        session_turns.c.terminal_evidence_json == turn["terminal_evidence_json"],
    ).values(terminal_evidence_json=saved))
    if written.rowcount != 1:
        raise RuntimeError("stale quota notice evidence")
    return saved


@outside_read_family("delivery_get")
def get_delivery(conn: Connection, delivery_id: str) -> dict[str, Any] | None:
    return _one(conn, select(message_deliveries).where(message_deliveries.c.id == delivery_id))


@outside_read_family("delivery_get")
def get_delivery_by_dedupe(conn: Connection, dedupe_key: str) -> dict[str, Any] | None:
    return _one(
        conn,
        select(message_deliveries).where(message_deliveries.c.dedupe_key == dedupe_key),
    )


def composer_delivery_key(
    session_id: str, reader: str, client_id: object, *, text: str, content: dict | None,
    answer_to: str | None, message_kind: str, voice: bool, quote=None, passages=None,
) -> str | None:
    if not isinstance(client_id, str) or not client_id.strip():
        return None
    # Older clients may recycle ids. Identify the actual input, not transient
    # send metadata (e.g. a voice retry's capture timing). A media token, not
    # its presentation URL or thumbnail dimensions, identifies an upload.
    body = dict(content or {})
    body["text"] = text
    if quote is not None:
        body[message_quotes.KEY] = message_quotes.request_key(quote)
    if passages:
        body[message_quotes.PASSAGES] = message_quotes.targets(passages)
    if isinstance(body.get("attachments"), list):
        attachments = body.pop("attachments")
        if attachments:
            body["attachments"] = [
                {"token": a["token"]} if isinstance(a, dict) and a.get("token") else a for a in attachments
            ]
    if isinstance(body.get("references"), list):
        targets = {"session": "session_id", "bot": "handle", "agent": "name", "mail": "address"}
        refs = body.pop("references")
        for ref in refs:
            kind = ref.get("kind") if isinstance(ref, dict) else None
            field = targets.get(kind) if isinstance(kind, str) else None
            target = {"kind": kind, field: ref[field]} if field and ref.get(field) else ref
            body.setdefault("references", []).append(target)
    identity = json.dumps(
        [session_id, reader, client_id, body, answer_to, message_kind, voice], sort_keys=True, separators=(",", ":"),
    )
    return f"composer:v1:{_sha256_text(identity)}"


# How long a client message id names one input (`composer_delivery_key`): a
# send repeated within it is the same Delivery. Told to the iOS App with the
# voice status (`client_message_id_hours`), which then repeats a voice POST
# whose answer it lost.
COMPOSER_DEDUPE_HOURS = 24


def existing_composer_delivery(conn: Connection, key: str) -> dict[str, Any] | None:
    """Caller holds the write lock through admission. Only release this key on expiry."""
    row = get_delivery_by_dedupe(conn, key)
    if row is not None:
        submitted = datetime.fromisoformat(row["submitted_at"].replace("Z", "+00:00"))
        now = datetime.fromisoformat(utc_now_iso().replace("Z", "+00:00"))
        if now < submitted + timedelta(hours=COMPOSER_DEDUPE_HOURS):
            return row
        conn.execute(update(message_deliveries).where(message_deliveries.c.id == row["id"]).values(dedupe_key=None))
    return None


def retryable_composer_rejection(event: dict[str, Any]) -> bool:
    reason = event.get('reason') or ''
    return event.get('kind') == 'retire' and not event.get('web_unsent') and (
        reason == 'internal_dispatch_unavailable' or reason.startswith('internal_dispatch_rejected_')
    )


def last_history_event(row: dict[str, Any]) -> dict[str, Any]:
    events = _history(row.get('delivery_history_json'))['events']
    return events[-1] if events and isinstance(events[-1], dict) else {}


def reserve_rejected_composer_delivery(conn: Connection, row: dict[str, Any]) -> dict[str, Any] | None:
    """Retry only our definitive pre-acceptance rejection, not a cancellation or an unknown write."""
    if row['state'] != 'retired' or not retryable_composer_rejection(last_history_event(row)):
        return None
    return cas_delivery(
        conn, row["id"], expected_version=row["version"], expected_states=("retired",),
        values={"state": "reserved", "retired_at": None}, history_event={"kind": "retry_dispatch"},
    )


def get_delivery_by_native_identity(
    conn: Connection,
    *,
    platform: str,
    native_message_id: str,
    scope_id: str | None,
    session_id: str | None = None,
    normalize_legacy: bool = False,
) -> dict[str, Any] | None:
    """Resolve one native event, including the pre-0045 unscoped key."""

    canonical_key = native_dedupe_key(
        platform,
        native_message_id,
        scope_id=scope_id,
    )
    if canonical_key is None:
        return None
    from storage.archive_reads import native_row, projection, snapshot

    if normalize_legacy and session_id:
        rehydrate(conn, session_id)
    with snapshot(conn) as db:
        def lookup(key):
            return get_delivery_by_dedupe(conn, key) or native_row(db, 'delivery_dedupe', key, target=session_id)

        delivery = lookup(canonical_key)
        if delivery is not None or scope_id is None:
            return delivery
        legacy_key = native_dedupe_key(platform, native_message_id)
        if legacy_key is None or legacy_key == canonical_key:
            return None
        delivery = lookup(legacy_key)
        if delivery is None or (session_id is not None and delivery['session_id'] != session_id):
            return None
        delivery_scope = _json_object(delivery.get('snapshot_json')).get('scope_id')
        if delivery_scope is None and delivery.get('message_id'):
            with projection(conn, [delivery['session_id']], ids=[delivery['message_id']], kinds={'messages'}):
                delivery_scope = conn.execute(
                    select(messages.c.scope_id).where(messages.c.id == delivery['message_id']).limit(1)
                ).scalar_one_or_none()
        if delivery_scope != scope_id:
            return None
        if not normalize_legacy:
            return delivery

    # Mutations must outlive the read savepoint.
    if delivery['session_id'] != session_id:
        rehydrate(conn, delivery['session_id'])
    result = conn.execute(
        update(message_deliveries)
        .where(message_deliveries.c.id == delivery["id"])
        .where(message_deliveries.c.dedupe_key == legacy_key)
        .values(dedupe_key=canonical_key)
    )
    if result.rowcount != 1:
        return get_delivery_by_dedupe(conn, canonical_key)
    delivery["dedupe_key"] = canonical_key
    return delivery


def delivery_admission_context(delivery: dict[str, Any]) -> dict[str, Any]:
    """Return immutable operational context captured by the admission event."""

    try:
        history = json.loads(str(delivery.get("delivery_history_json") or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    events = history.get("events") if isinstance(history, dict) else None
    for event in events or []:
        if not isinstance(event, dict) or event.get("kind") != "admission":
            continue
        context = event.get("context")
        return dict(context) if isinstance(context, dict) else {}
    return {}


def initial_delivery_event(delivery: Mapping[str, Any]) -> Mapping[str, Any]:
    """The event recorded when this Delivery was reserved, not later annotations."""
    events = _history(delivery.get("delivery_history_json"))["events"]
    first = events[0] if events else None
    return first if isinstance(first, Mapping) else {}


def delivery_input_device(delivery: dict[str, Any]) -> str | None:
    """Only an original admission event can attest the input device."""
    event = initial_delivery_event(delivery)
    device = event.get("input_device_id") if event.get("kind") == "admission" else None
    return device if isinstance(device, str) and device else None


def delivery_has_history_event(delivery: dict[str, Any], *, kind: str) -> bool:
    """Return whether a Delivery recorded an event of the requested kind."""

    events = _history(delivery.get("delivery_history_json"))["events"]
    return any(
        isinstance(event, dict) and str(event.get("kind") or "") == kind
        for event in events
    )


def failure_retry_binding(
    delivery: dict[str, Any], *, unclaimed_only: bool = False
) -> dict[str, Any] | None:
    """Server-written action provenance, never caller Message metadata."""
    for event in reversed(_history(delivery.get("delivery_history_json"))["events"]):
        if unclaimed_only and event.get("kind") == "start" and event.get("outcome") in {"claimed", "opened"}:
            return None
        if event.get("kind") == FAILURE_RETRY_HISTORY_KIND:
            # A carry wake is not a reserved input. The existing FIFO and outage
            # owners must never bypass a hold or retire it as a stale retry.
            return None if unclaimed_only and event.get("carry_wake") else event
    return None


def admitted_by_policy_reason(delivery: dict[str, Any], reason: str) -> bool:
    """Whether the admission decision recorded in the Delivery's history gave this reason."""
    for event in _history(delivery.get("delivery_history_json"))["events"]:
        if event.get("kind") == "admission":
            policy = event.get("policy")
            return isinstance(policy, dict) and policy.get("reason") == reason
    return False


def failure_retry_state(delivery: dict[str, Any]) -> str:
    """An original queued input predates its retry; await this action's admission."""
    state = str(delivery["state"])
    if state == "queued":
        for event in reversed(_history(delivery.get("delivery_history_json"))["events"]):
            if event.get("kind") in {"start", "queue"}:
                break
            if event.get("kind") == FAILURE_RETRY_HISTORY_KIND:
                return "reserved"
    return state


def explicit_start_retry_receipt(delivery: dict[str, Any]) -> dict[str, Any] | None:
    """Read the durable hold, never caller-supplied Message metadata."""
    completed_no_write = False
    for event in reversed(_history(delivery.get("delivery_history_json"))["events"]):
        if event.get("kind") == FAILURE_RETRY_HISTORY_KIND or event.get("model_arrived"):
            return None
        if event.get("kind") == "start":
            receipt = event.get("receipt") or {}
            if (
                event.get("outcome") == "not_written"
                and receipt.get("requires_explicit_retry") is True
            ):
                return dict(receipt)
            if event.get("outcome") == "not_written":
                # Send now grants one attempt, not permission to clear a hold.
                # A different no-write failure must preserve that boundary too.
                completed_no_write = True
                continue
            if completed_no_write and event.get("outcome") in {"claimed", "opened"}:
                continue
            return None
    return None


def requires_explicit_start_retry(delivery: dict[str, Any]) -> bool:
    """An unwritten permanent failure stays queued until its owner retries it."""
    return explicit_start_retry_receipt(delivery) is not None


def waits_for_a_model(delivery: dict[str, Any]) -> bool:
    """Words refused only because their chat had no model. Those of an older Avibe lack the mark and wait for Send now."""
    receipt = explicit_start_retry_receipt(delivery)
    return receipt is not None and receipt.get("until_a_model") is True


def model_had_arrived(delivery: dict[str, Any]) -> bool:
    """Whether it has gone by itself for a model before. Refused again, it only goes on waiting: its sender has been told."""
    return any(event.get("model_arrived") for event in _history(delivery.get("delivery_history_json"))["events"])


def consecutive_prewrite_start_failures(delivery: dict[str, Any]) -> int:
    """Count startup failures since Retry, without charging concurrency refusal."""
    count = 0
    for event in reversed(_history(delivery.get("delivery_history_json"))["events"]):
        if event.get("kind") == FAILURE_RETRY_HISTORY_KIND:
            break
        if event.get("kind") != "start":
            continue
        if event.get("outcome") in {"claimed", "opened"}:
            continue
        receipt = event.get("receipt") or {}
        if receipt.get("reason") == "refused_concurrent_turn":
            continue
        if (
            event.get("outcome") != "not_written"
            or receipt.get("kind") != "definitive_prewrite_failure"
            or receipt.get("reason") != "no_terminal_result"
        ):
            break
        count += 1
    return count


def live_turn_predicate() -> ColumnElement[bool]:
    # SQLite cannot match the live-session partial index against IN (?, ?).
    return session_turns.c.state.in_([literal(state, literal_execute=True) for state in TURN_OWNER_STATES])


def open_turn_keys(*criteria: ColumnElement[bool]) -> CompoundSelect:
    """Seek the disjoint live and waiting partial indexes separately."""
    turns = select(session_turns.c.id, session_turns.c.session_id).where(*criteria)
    return union_all(
        turns.where(live_turn_predicate()),
        turns.where(session_turns.c.state == literal("waiting", literal_execute=True)),
    )


def _active_turn_query(session_id: str, *columns) -> Select[Any]:
    # Match the unique partial index: there cannot be two owners to sort.
    return select(*columns).where(session_turns.c.session_id == session_id, live_turn_predicate()).limit(1)


@outside_read_family("turn_get")
def active_turn(conn: Connection, session_id: str) -> dict[str, Any] | None:
    return _one(conn, _active_turn_query(session_id, session_turns))


@outside_read_family("turn_get")
def active_turn_created_at(conn: Connection, session_id: str) -> str | None:
    """The live owner's creation time without dispatch text and receipts."""
    return conn.scalar(_active_turn_query(session_id, session_turns.c.created_at))


#: How an older version admitted the owner's words in a topic, in a Harness envelope. Such rows are only read.
OWNER_TOPIC_REASON = "owner_topic"
_FIFO_INDEX = "ix_message_deliveries_session_order"


def _ordering_sql(*, include_claimable: bool, pinned: bool) -> TextualSelect:
    states = ", ".join(f"'{state}'" for state in FENCE_STATES)
    wanted = f"state IN ({states})"
    if include_claimable:
        claimable = ", ".join(f"'{state}'" for state in CLAIMABLE_QUEUE_STATES)
        wanted += f" OR (priority IN ('p1', 'p3') AND state IN ({claimable}))"
    columns = ", ".join(column.name for column in message_deliveries.c)
    hint = f" INDEXED BY {_FIFO_INDEX}" if pinned else ""
    return text(
        f"SELECT {columns} FROM message_deliveries{hint} "
        f"WHERE session_id = :session_id AND ({DELIVERY_SESSION_ORDER_PREDICATE}) AND ({wanted}) "
        "ORDER BY submitted_at, id"
    ).columns(*message_deliveries.c)


# The released DDL, as written by the model and by migration 0044. Only this
# index is session-bounded, FIFO-ordered and limited to live rows; a same-name
# redefinition (other keys, or a predicate that keeps terminal rows) is not pinned.
_FIFO_INDEX_DDL = frozenset({
    f"CREATE INDEX {_FIFO_INDEX} ON message_deliveries (session_id, submitted_at, id) "
    f"WHERE {DELIVERY_SESSION_ORDER_PREDICATE}",
    f"CREATE INDEX {_FIFO_INDEX} ON message_deliveries (session_id, submitted_at, id) "
    "WHERE state in ('reserved','queued','claimed','pending_steer','steering','reconciling_steer')",
})
_PIN_REFUSED = {f"no such index: {_FIFO_INDEX}", "no query solution"}


def _fifo_index_is_released(conn: Connection) -> bool:
    sql = conn.exec_driver_sql(
        "SELECT sql FROM sqlite_schema WHERE type = 'index' AND name = ? AND tbl_name = 'message_deliveries'",
        (_FIFO_INDEX,),
    ).scalar()
    return sql in _FIFO_INDEX_DDL


def _ordering_rows(conn: Connection, session_id: str, *, include_claimable: bool = True) -> CursorResult[Any]:
    """Live rows in FIFO order, streamed from the partial FIFO index.

    Pinned because a planner (for example with statistics) can otherwise prefer
    ix_message_deliveries_session_state for the IN terms and sort the whole live
    set. The WHERE repeats the index predicate, which INDEXED BY needs for a
    partial index. The pin is used only when the index has the released DDL; if
    SQLite still refuses it while preparing (the index changed since the check),
    nothing has been read and the same query runs unpinned. A missing or
    redefined index costs a sort, never a wrong row.
    """
    params = {"session_id": session_id}
    if _fifo_index_is_released(conn):
        try:
            return conn.execute(_ordering_sql(include_claimable=include_claimable, pinned=True), params)
        except OperationalError as error:
            if str(error.orig) not in _PIN_REFUSED:
                raise
    return conn.execute(_ordering_sql(include_claimable=include_claimable, pinned=False), params)


def _owner_topic(row: Mapping[str, Any]) -> bool:
    # Skip decoding unrelated Harness histories on the existing queue paths.
    return OWNER_TOPIC_REASON in (row.get("delivery_history_json") or "") and admitted_by_policy_reason(
        row, OWNER_TOPIC_REASON
    )


def person_input(conn: Connection, row: dict[str, Any], *, snapshot: Mapping[str, Any] | None = None) -> bool:
    # Some older run-owned submissions have user-shaped snapshots. Canceling
    # that run must not turn its input into work for the person.
    snapshot = snapshot or _json_object(row.get("snapshot_json"))
    human = snapshot.get("source") == "user" and snapshot.get("author") == "user"
    return (human or _owner_topic(row)) and not agent_run_ids_for_delivery(conn, row)


def sent_by_person(conn: Connection, row: dict[str, Any], *, payload: Mapping[str, Any] | None = None) -> bool:
    """Whether a person sent this input, in Avibe, on one of its pages or in a room of a chat app."""
    from core.show_session_events import SHOW_TRIGGER_KIND

    payload = payload or execution_delivery_payload(conn, row)
    provenance = scheduled_delivery_provenance(payload)
    if provenance and provenance["platform_specific"].get("im_origin"):
        return True
    page = payload["source"] == payload["author"] == "harness" and payload["author_name"] in SHOW_TRIGGER_KIND.values()
    return page or person_input(conn, row, snapshot=payload)


def person_words(conn: Connection, row: dict[str, Any]) -> bool:
    """A person's words, even on a retry or a carry. A reaction needs no answer."""
    payload = execution_delivery_payload(conn, row)
    return sent_by_person(conn, row, payload=payload) and not (payload.get("metadata") or {}).get("reaction")


def person_began_turn(conn: Connection, turn_id: str) -> bool:
    """Whether a person's own new message is among those that opened this Turn: no retry, carry, trial or emoji."""
    return any(not is_outage_trial(row, turn_id) and failure_retry_binding(row) is None
               and turn_carry(row) is None and person_words(conn, row)
               for row in initial_deliveries_for_turn(conn, turn_id))


def _partner_admission(row: Mapping[str, Any], conn: Connection | None = None) -> Mapping[str, Any] | None:
    # Bot IM carries its origin in a Harness-shaped snapshot. The admission
    # decision, not the author's name or supplied metadata, identifies it.
    from storage.agent_session_rows import is_bot_session, is_bot_session_id

    event = initial_delivery_event(row)
    policy = event.get("policy")
    reason = policy.get("reason") if isinstance(policy, dict) else None
    sid = row["session_id"]
    if reason in ("bot_conversation", OWNER_TOPIC_REASON) or (
        reason == "source:im"
        and (is_bot_session_id(sid) or (conn is not None and is_bot_session(conn, sid)))
    ):
        return event
    return None


def holds_partner_input(row: Mapping[str, Any], conn: Connection | None = None) -> bool:
    """A lost wake must not cost each later sender a fresh wait budget."""
    admission = _partner_admission(row, conn=conn)
    if not admission:
        return False
    if row["state"] != "reserved":
        return row["state"] in ("pending_steer", "steering")
    # Avibe stamps the first event locally, even for IM. submitted_at can move.
    try:
        return datetime.now(timezone.utc) - _utc_instant(str(admission.get("at"))) < PARTNER_RESERVATION_HOLD
    except (TypeError, ValueError):
        return False


def first_partner_slot(conn: Connection, candidates: Select[Any], first: dict[str, Any]) -> dict[str, Any]:
    """Only replace a partner P1 slot, among live candidates for this Session or Turn."""
    delivery = get_delivery(conn, first["delivery_id"]) if "delivery_id" in first else first
    if not delivery or delivery["priority"] != "p1" or not _partner_admission(delivery, conn=conn):
        return first
    query = candidates.order_by(None).where(message_deliveries.c.priority == "p1").add_columns(
        literal_column("message_deliveries.rowid").label("seq")
    )
    rows = conn.execute(query).mappings()
    earliest = min((r for r in rows if _partner_admission(r, conn=conn)), key=lambda r: r["seq"], default=None)
    return {k: earliest[k] for k in first} if earliest else first


def earlier_partner_input(conn: Connection, row: dict[str, Any], turn_id: str | None) -> str | None:
    """Nearest still-unclaimed input, including a steer still preparing or awaiting its receipt.

    SQLite serializes inserts; compare rowids only within this statement, never
    save one as an identity. IM timestamps can have whole-second precision and
    delivery IDs can be allocated before the reserving transaction starts.
    """
    if row["priority"] != "p1" or not _partner_admission(row, conn=conn):
        return None
    rows = conn.execute(text(
        "SELECT rowid AS seq, id, session_id, state, delivery_history_json FROM message_deliveries "
        "WHERE session_id = :sid AND priority = 'p1' AND state IN ('reserved', 'pending_steer', 'steering') "
        "AND CASE WHEN state = 'reserved' THEN 1 ELSE current_target_turn_id = :turn END "
        "AND rowid < (SELECT rowid FROM message_deliveries WHERE id = :did)"
    ), {"sid": row["session_id"], "turn": turn_id, "did": row["id"]})
    previous = max((r for r in rows.mappings() if holds_partner_input(r, conn=conn)), key=lambda r: r["seq"], default=None)
    return previous["id"] if previous else None


def _person_to_bot(conn: Connection, row: dict[str, Any]) -> bool:
    from storage.agent_session_rows import is_bot_session

    return person_input(conn, row) and (
        admitted_by_policy_reason(row, "bot_conversation") or is_bot_session(conn, row["session_id"])
    )


def _fifo_candidates(
    conn: Connection, rows: CursorResult[Any], *, automatic: bool,
) -> Iterator[dict[str, Any]]:
    """One priority per batch, FIFO within it. Never cross an unresolved write."""
    behind_outage = False
    ordinary = []
    urgent = False
    fence = None
    for candidate in rows.mappings():
        row = dict(candidate)
        if row["state"] != "queued" and fence is None:
            if urgent:
                return
            if not ordinary:
                yield row
                return
            fence = row
        if fence is not None:
            # Look past this fence only to reserve the next slot, never to
            # claim it. A person's Bot steer may settle after the target ends.
            if row["priority"] == "p1" and (row["state"] == "queued" or _person_to_bot(conn, row)):
                yield fence
                return
            continue
        if waiting_for_external_input(row):
            if automatic and current_parked_carry(row).get("model_arrived"):
                break  # Words that waited for a model are about to go. Nothing written after them goes first.
            # Ordinary parked carries still need fresh work to release them.
            # A route hold instead has its own recovery owner and keeps its place.
            if automatic and not behind_outage and outage_route(conn, row) is not None:
                behind_outage = True
            continue
        if behind_outage and failure_retry_binding(row, unclaimed_only=True) is None:
            snapshot = _json_object(row.get("snapshot_json"))
            if (snapshot.get("author") != "user" or snapshot.get("source") == "harness") and not _owner_topic(row):
                continue
        if row["priority"] == "p1":
            urgent = True
            yield row
        elif not urgent:
            ordinary.append(row)
    if not urgent:
        yield from ordinary


def behind_emojis(conn: Connection, session_id: str, delivery_id: str) -> None:
    """Emojis that wait go behind this row: the page shows none of them, and offers to send this one now."""
    wanted = get_delivery(conn, delivery_id)
    if not wanted or wanted["session_id"] != session_id or wanted["state"] != "queued":
        return
    # Whole seconds: within the same one the older id would stay ahead. And one with priority always would.
    behind = (_utc_instant(wanted["submitted_at"]) + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    c = message_deliveries.c
    for row in conn.execute(select(c.id, c.version, c.snapshot_json).where(c.session_id == session_id, c.state == "queued")).mappings().all():
        if _json_object(_json_object(row["snapshot_json"]).get("metadata_json")).get("reaction") is True:
            cas_delivery(conn, row["id"], expected_version=int(row["version"]), expected_states=("queued",),
                         values={"submitted_at": behind, "priority": wanted["priority"]})


def ordering_head(
    conn: Connection,
    session_id: str,
    *,
    include_claimable: bool = True,
    automatic: bool = False,
) -> dict[str, Any] | None:
    """Next runnable queued row or unresolved ordering fence.

    Explicit promotion and the outage owner's fence check use the underlying
    order. Automatic work must use the same filter as its batch claim.
    """
    with _ordering_rows(conn, session_id, include_claimable=include_claimable) as rows:
        return next(_fifo_candidates(conn, rows, automatic=automatic), None)


def claimable_fifo_head(conn: Connection, session_id: str) -> dict[str, Any] | None:
    head = ordering_head(conn, session_id, automatic=True)
    return head if head is not None and head["state"] == "queued" else None


def claimable_fifo_prefix(conn: Connection, session_id: str, *, automatic: bool = True) -> list[dict[str, Any]]:
    """Queued prefix before the first unresolved ordering fence."""
    with _ordering_rows(conn, session_id) as rows:
        prefix: list[dict[str, Any]] = []
        for row in _fifo_candidates(conn, rows, automatic=automatic):
            if row["state"] != "queued":
                break
            prefix.append(delivery_payload(row))
    return prefix


def _unconfirmed_input_payload(row: dict[str, Any]) -> dict[str, Any] | None:
    """Only a final unconfirmed receipt exposes a retired input. Dismissal supersedes it."""
    if row["state"] != "retired":
        return None
    events = _history(row["delivery_history_json"])["events"]
    last = events[-1] if events else None
    if isinstance(last, dict) and last.get("web_unsent") is True and is_web_composer_input(row):
        reason = last.get("unsent_reason")
        return {**delivery_payload(row), "unconfirmed": True, "unsent": True, **({"unsent_reason": reason} if isinstance(reason, str) and reason else {})}
    if not isinstance(last, dict) or (last.get("kind"), last.get("outcome")) not in (
        ("steer", STEER_UNCONFIRMED), ("start", START_UNCONFIRMED),
    ):
        return None
    payload = delivery_payload(row)
    return {**payload, "unconfirmed": True} if payload["source"] == "user" else None


def words_of_his(conn: Connection, delivery_id: str) -> str:
    """What has become of a message he wrote: it ``waits``, nobody has begun with it; it is ``away``; it was ``read``;
    it is ``unsent`` and stands so in the chat; or he took it ``back``, or it came to nothing."""
    row = get_delivery(conn, delivery_id)
    if row is None:
        return "back"
    if row["state"] == "retired":
        unsent = _unconfirmed_input_payload(row) is not None or retryable_composer_rejection(last_history_event(row))
        return "unsent" if unsent else "back"
    if row["state"] == "accepted":
        return "read"
    return "waits" if row["state"] in ("reserved", "queued") else "away"


def tell_above(conn: Connection, delivery_id: str, lines: list[str]) -> None:
    """These lines about his emojis stand above a message of his that nobody has begun with, instead of those that did."""
    row = get_delivery(conn, delivery_id)
    snapshot = _verified_snapshot(row)
    metadata = _json_object(snapshot["metadata_json"])
    metadata.pop(TICKED, None)
    snapshot["metadata_json"] = _canonical_json({**metadata, **({TICKED: lines} if lines else {})})
    saved = _canonical_json(snapshot)
    if cas_delivery(conn, delivery_id, expected_version=int(row["version"]), expected_states=(row["state"],),
                    values={"snapshot_json": saved, "snapshot_sha256": _sha256_text(saved)}) is None:
        raise RuntimeError("Delivery changed under the writer")


def dismiss_unconfirmed_steer(conn: Connection, row: dict[str, Any]) -> bool:
    """Hide the authorized queue item without deleting its snapshot or reopening it."""
    if _unconfirmed_input_payload(row) is None:
        return False
    return cas_delivery(
        conn, row["id"], expected_version=row["version"], expected_states=("retired",),
        values={}, history_event={"kind": "unconfirmed_dismissed"},
    ) is not None


def is_quota_row(row: Mapping[str, Any]) -> bool:
    key = row.get("dedupe_key")
    return isinstance(key, str) and (key == f"quota:{row.get('session_id')}" or key.startswith("quota-member:"))


def for_the_agent_alone(row: Mapping[str, Any]) -> bool:
    """A line of the system's (``core.closing_slip.ask_again``): it waits with the inputs of its Session, and nobody is shown it."""
    return str(row["dedupe_key"] or "").startswith("closing_net:")


@outside_read_family("queue_list")
def count_queued(conn: Connection, session_id: str) -> int:
    """Count the operational queue without sorting or loading Delivery snapshots."""
    # delivery_payload always returns a dict, even for missing or invalid JSON.
    # Only retired (unconfirmed) inputs can be omitted for lack of a payload.
    c = message_deliveries.c
    query = select(c.session_id, c.dedupe_key).where(c.session_id == session_id, c.state == "queued")
    return sum(1 for row in conn.execute(query).mappings() if not is_quota_row(row) and not for_the_agent_alone(row))


def is_web_composer_input(row: Mapping[str, Any]) -> bool:
    """Only the stored admission policy can identify a person's Web reservation."""
    return any(admitted_by_policy_reason(row, reason) for reason in (
        "source:web_composer", "bot_conversation", STEER_SESSION_MESSAGES_REASON,
    ))


def _shown_state(row: Mapping[str, Any]) -> str:
    """The state a page is told. A steer whose receipt is in is on its way, and its Message comes next: only one
    without a receipt is in doubt, and a page takes that one out of the chat."""
    if row["state"] == "reconciling_steer" and row.get("current_receipt_outcome") == "accepted":
        return "steering"
    return row["state"]


def starts_next_turn(conn: Connection, row: dict[str, Any]) -> bool:
    """It was meant for a Turn that is over by now, or was just ending when it came (``ending``), and the next one begins
    with it. Whatever that one does not take along (``core.session_turns._collect_delivery_segment``), or a hold on the
    queue lets stand, waits."""
    last = last_history_event(row) if row["state"] == "queued" else {}
    if last.get("kind") != "steer" or last.get("outcome") not in ("refused", "not_active"):
        return False
    live = active_turn(conn, row["session_id"])
    ending = last["outcome"] == "not_active" or (last.get("receipt") or {}).get("reason") in ("run_closed", "runtime_closing")
    if live is not None and not (ending and live["id"] == last.get("turn_id")):
        return False
    batch: list[dict[str, Any]] = []
    for queued in claimable_fifo_prefix(conn, row["session_id"]):
        batch.append(queued)
        if queued["id"] == row["id"]:
            alone = len(batch) == 1
            return not batch[0]["requires_explicit_retry"] and (alone or all(
                message_merge_identity(item) == message_merge_identity(batch[0]) and not item["native_message_id"] for item in batch
            ))
    return False


@outside_read_family("queue_list")
def list_queued(
    conn: Connection, session_id: str, *, include_steering: bool = False
) -> list[dict[str, Any]]:
    """Operational reads stay queued-only. Web includes waiting sends, steers and unconfirmed inputs."""
    c = message_deliveries.c
    query = select(message_deliveries).where(c.session_id == session_id)
    if include_steering:
        # Use the Session/state index and prefilter history before decoding snapshots.
        query = query.where(
            c.state.in_(("reserved", "queued", "pending_steer", "steering", "reconciling_steer", "retired")),
            or_(c.state != "retired", and_(
                or_(c.delivery_history_json.contains(STEER_UNCONFIRMED), c.delivery_history_json.contains(START_UNCONFIRMED),
                    c.delivery_history_json.contains('"web_unsent":true')),
                func.instr(c.delivery_history_json, '"kind":"unconfirmed_dismissed"') == 0,
            )),
        ).order_by(c.state == "retired")
    else:
        query = query.where(c.state == "queued")
    result = []
    # A live steer is not yet queued for the next Turn. Only give the
    # priority slot to a queued P1, keeping other projections chronological.
    first = and_(c.state == "queued", c.priority == "p1").desc()
    for row in conn.execute(query.order_by(first, c.submitted_at, c.id)).mappings():
        if is_quota_row(row) or include_steering and for_the_agent_alone(row):
            continue  # A wait has its own Stop, not a queue item to edit or send.
        if row["state"] == "reserved" and not is_web_composer_input(row):
            continue
        payload = _unconfirmed_input_payload(dict(row)) if row["state"] == "retired" else delivery_payload(dict(row))
        if include_steering and payload is not None and (payload.get("metadata") or {}).get("reaction") is True:
            continue  # An emoji a person put on a message. It stands there, and waits nowhere else.
        if payload is not None:
            if include_steering and row["state"] != "retired":
                payload = {**payload, "state": _shown_state(row), **({"next_turn": True} if starts_next_turn(conn, dict(row)) else {})}
            result.append(payload)
    return result


def _delivery_payload_from_snapshot(
    row: dict[str, Any],
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    content = _json_object(snapshot.get("content_json"))
    if snapshot.get("content_text") is not None:
        # An accepted Delivery reads its Message instead of the original snapshot.
        content.setdefault("text", snapshot["content_text"])
    metadata = _json_object(snapshot.get("metadata_json"))
    retry_receipt = explicit_start_retry_receipt(row) if row.get("state") == "queued" else None
    return {
        "id": row["id"],
        "delivery_id": row["id"],
        "message_id": row.get("message_id"),
        "turn_id": row.get("turn_id"),
        "turn_role": row.get("turn_role"),
        "turn_position": row.get("turn_position"),
        "session_id": row.get("session_id"),
        **({"room_id": row["room_id"]} if row.get("room_id") else {}),
        "scope_id": snapshot.get("scope_id"),
        "platform": snapshot.get("platform"),
        "author": snapshot.get("author"),
        "type": snapshot.get("type"),
        "source": snapshot.get("source"),
        "author_id": snapshot.get("author_id"),
        "author_name": snapshot.get("author_name"),
        "native_message_id": snapshot.get("native_message_id"),
        "parent_native_message_id": snapshot.get("parent_native_message_id"),
        "message_kind": (
            normalize_message_kind(snapshot.get("message_kind"))
            if "message_kind" in snapshot
            else message_kind_from_metadata(metadata)
        ),
        "text": snapshot.get("content_text") or content.get("text") or "",
        "content": content,
        "metadata": metadata,
        "dispatch_text": row.get("dispatch_text") or "",
        "priority": row.get("priority"),
        "state": row.get("state"),
        "requires_explicit_retry": retry_receipt is not None,
        "retry_reason": retry_receipt.get("reason") if retry_receipt is not None else None,
        # It goes by itself once its chat has a model, and until it has gone: another chat may be first, and be refused.
        **({"waits_for_model": True} if row.get("state") == "queued" and (
            (current_parked_carry(row) or {}).get("model_arrived") if retry_receipt is None else retry_receipt.get("until_a_model")
        ) else {}),
        "created_at": row.get("submitted_at"),
        "submitted_at": row.get("submitted_at"),
        "updated_at": row.get("updated_at"),
        "retired_at": row.get("retired_at"),
        "version": row.get("version"),
    }


def delivery_payload(row: dict[str, Any]) -> dict[str, Any]:
    snapshot = _json_object(row.get("snapshot_json"))
    if snapshot and continues_context(row):
        snapshot = _continuation_snapshot(snapshot)
        row = {**row, 'dispatch_text': snapshot['content_text']}
    return _delivery_payload_from_snapshot(row, snapshot)


def execution_delivery_payload(conn: Connection, delivery: dict[str, Any]) -> dict[str, Any]:
    """Read a delivery's immutable message snapshot when one is available."""
    snapshot = message_for_delivery(conn, delivery) if delivery.get("message_id") else None
    return _delivery_payload_from_snapshot(delivery, snapshot) if snapshot else delivery_payload(delivery)


def delivery_has_remote_resource_context(row: dict[str, Any]) -> bool:
    """Return whether an immutable Delivery snapshot records remote origin."""

    metadata = delivery_payload(row).get("metadata")
    return isinstance(metadata, dict) and isinstance(
        metadata.get("resource_user_context"),
        dict,
    )


def scheduled_delivery_provenance(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Only a host harness Delivery can restore scheduling authority."""
    if payload.get("source") != "harness":
        return None
    metadata = payload.get("metadata")
    provenance = metadata.get("scheduled_provenance") if isinstance(metadata, Mapping) else None
    spec = provenance.get("platform_specific") if isinstance(provenance, dict) else None
    return provenance if isinstance(spec, Mapping) else None


def metadata_without_delegated_owner(metadata: object) -> dict[str, Any]:
    """Project the two known owner locations without changing stored metadata."""
    result = dict(metadata) if isinstance(metadata, dict) else {}
    result.pop("delegated_memory_owner", None)
    provenance = result.get("scheduled_provenance")
    spec = provenance.get("platform_specific") if isinstance(provenance, dict) else None
    nested = spec.get("message_metadata") if isinstance(spec, dict) else None
    if isinstance(nested, dict):
        public_nested = dict(nested)
        public_nested.pop("delegated_memory_owner", None)
        result["scheduled_provenance"] = {
            **provenance, "platform_specific": {**spec, "message_metadata": public_nested},
        }
    return result


def public_message_metadata(
    metadata: dict[str, Any], *, include_local_error_detail: bool = False,
) -> dict[str, Any]:
    """Hide execution identity and management-only diagnostics on public reads."""
    def without_private_fields(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: without_private_fields(item) for key, item in value.items()
                if key not in {'resource_user_context', 'delegated_memory_owner', '_answer_reference',
                               '_successors', 'held_revision', 'frozen_from', 'attempt_fence', 'revising_until',
                               'claude_process_exited', 'claude_resume', 'quota_notice', 'carry_render', 'header_said', 'answers_words', 'failed_message_words', revision_replies.FACTS, TICKED, _ACCEPTED_MESSAGE_KIND_KEY}
                and not str(key).startswith(("_web_push_", "_memory_"))
                and (include_local_error_detail or key != "local_error_detail")
            }
        if isinstance(value, list):
            return [without_private_fields(item) for item in value]
        return value

    return without_private_fields(metadata if isinstance(metadata, dict) else {})


def public_delivery_payload(row: dict[str, Any], conn=None, context=None) -> dict[str, Any]:
    return public_delivery_payloads([row], conn, context)[0]


def public_delivery_payloads(rows, conn, context):
    projected = message_quotes.project(conn, [_public_delivery(row, conn) for row in rows], context, editable=True)
    if conn is not None and projected:
        from core.mention_resolution import enrich_message_rows_in_conn
        from storage import seen_messages

        seen_messages.attach(conn, projected)
        enrich_message_rows_in_conn(conn, projected, authorization_context=context)
    return projected


def _public_delivery(row, conn=None):
    """Return a Delivery payload without server-owned identity metadata, addressed to its room."""

    payload = (
        dict(row)
        if "content" in row and "metadata" in row
        else {**delivery_payload(row), "state": _shown_state(row),
              **({"next_turn": True} if conn is not None and starts_next_turn(conn, row) else {})}
    )
    if room := payload.pop("room_id", None):
        payload["session_id"] = room
        for key in ("id", "delivery_id", "message_id"):
            payload[key] = payload.get(key) and shown_id(payload[key])
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        payload["metadata"] = public_message_metadata(metadata)
    return payload


_MESSAGE_MERGE_IDENTITY_FIELDS = (
    "scope_id",
    "platform",
    "author",
    "type",
    "source",
    "author_id",
    "author_name",
    "parent_native_message_id",
    "message_kind",
)


def admitted_authority(snapshot: Any) -> dict[str, Any] | None:
    """The authority an input was admitted with, from its immutable snapshot.

    A scheduled Task's Run does not keep it (its definition's current authority is
    passed to the admitted input instead), so a notice about the input takes it here.
    """
    metadata = _json_object(_json_object(snapshot).get("metadata_json"))
    provenance = metadata.get("scheduled_provenance")
    spec = provenance.get("platform_specific") if isinstance(provenance, Mapping) else None
    nested = spec.get("message_metadata") if isinstance(spec, Mapping) else None
    for value in (metadata, nested):
        if isinstance(value, Mapping) and "resource_user_context" in value:
            context = value["resource_user_context"]
            return context if isinstance(context, dict) else {}  # One that cannot be read is somebody unknown.
    return None


def person_of(authority: Mapping[str, Any] | None):
    """Whom a snapshot of rights stands for. None is the Owner at this machine; what is empty, or no longer holds, is nobody."""
    from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY, resource_user_context_from_metadata
    from vibe.authorization import AuthorizationContext, instance_owner_context

    if authority is None:
        return instance_owner_context()
    return (resource_user_context_from_metadata({RESOURCE_USER_CONTEXT_METADATA_KEY: authority}) if authority else None
            ) or AuthorizationContext(is_remote=True)


def for_same_person(conn: Connection, delivery: Mapping[str, Any], turn: Mapping[str, Any]) -> bool:
    """Whether an input comes from the person this Turn runs for. Without a snapshot that is the Owner at this machine."""
    from vibe.authorization import same_person

    def person(row):
        snapshot = (message_for_delivery(conn, row) or row["snapshot_json"]) if row else None
        return person_of(admitted_authority(snapshot) if snapshot else {})  # What is gone is nobody, not the Owner.

    return same_person(person(delivery), person(get_delivery(conn, turn["initial_delivery_id"])))


def _delegated_authority_merge_identity(metadata: Mapping[str, Any]) -> str:
    provenance = metadata.get("scheduled_provenance")
    spec = provenance.get("platform_specific") if isinstance(provenance, Mapping) else None
    nested = spec.get("message_metadata") if isinstance(spec, Mapping) else None
    # Compare raw authority, including absent/malformed values, before batching.
    # Execution IDs and unrelated metadata must not disable normal coalescing.
    return _canonical_json([
        {"resource_user_context": value.get("resource_user_context")}
        if isinstance(value, Mapping) else None
        for value in (metadata, nested)
    ])


def message_merge_identity(value: dict[str, Any]) -> tuple[Any, ...]:
    """Return the Message fields that must stay singular after batching."""

    metadata = value.get("metadata")
    if not isinstance(metadata, dict):
        metadata = _json_object(value.get("metadata_json"))
    kind = (
        normalize_message_kind(value.get("message_kind"))
        if "message_kind" in value
        else message_kind_from_metadata(metadata)
    )
    content = value.get("content") or _json_object(value.get("content_json"))
    return (
        *(value.get(field) for field in _MESSAGE_MERGE_IDENTITY_FIELDS[:-1]),
        kind,
        # Queue projections normalize message_kind before collection, so do not
        # use that field's presence to detect a released pre-author_id row here.
        # Preserve its effective author before merging discards later metadata.
        # An explicit modern author wins; resource authority remains a separate
        # discriminator below. No private compatibility field is projected out.
        legacy_admitted_user_id(metadata)
        if value.get("platform") == "avibe" and not value.get("author_id") else None,
        _delegated_authority_merge_identity(metadata),
        # One Message stands in one room. rc20 marked a wake for a topic by its id alone: it stays on its own too.
        value.get("room_id"),
        str(value.get("id") or "").startswith(TOPIC_INPUT),
        # Dictated and typed inputs never share a batch: the merged Message keeps the first
        # one's metadata, and the Agent reads one input mode per input (``is_voice_input``).
        is_voice_input(metadata),
        # Authenticated Surface ingress sets this split-only discriminator.
        # It is never evidence of routing authority (the admission owns that).
        metadata.get("surface_merge_id"),
        # One materialized Message has room for exactly one quote.
        _canonical_json(content.get(message_quotes.KEY)),
        # Passages stand at a place in their own text, so a message with some is taken by itself.
        value.get("id") if content.get(message_quotes.PASSAGES) else None,
        # So does the news of a matter: what the Session told itself belongs to that one (``storage.matters``).
        value.get("id") if _json_object(_json_object(metadata.get("scheduled_provenance")).get("platform_specific")).get("matter") else None,
        # What he ticked before these words stands above them, and not above what he wrote before he ticked it.
        _canonical_json(metadata.get(TICKED)),
        # A single frozen reference cannot describe unrelated queued inputs.
        metadata.get('answers_message') if isinstance(metadata.get('answers_message'), str) else None,
        # A batch carries one terminal label, just as it carries one input mode.
        source_label(metadata, value.get("platform")),
        # Nor do carried and fresh inputs: the carry line covers exactly what was carried.
        str(metadata.get("turn_carry") or "") if isinstance(metadata.get("turn_carry"), str) else "",
    )


def has_substantive_input(
    dispatch_text: str | None,
    *,
    has_attachments: bool = False,
) -> bool:
    """Whether an admission contains text or a previously resolved attachment."""

    return bool(str(dispatch_text or "").strip()) or has_attachments


def has_substantive_content(
    delivery: dict[str, Any],
    *,
    has_attachments: bool = False,
) -> bool:
    """Whether a reserved Delivery can produce a meaningful backend input."""

    return has_substantive_input(
        delivery.get("dispatch_text"),
        has_attachments=has_attachments,
    )


def list_queued_page(conn: Connection, session_id: str, *, page_request: Any) -> Any:
    from storage.pagination import page_result_from_limit_plus_one

    query = (
        select(message_deliveries)
        .where(message_deliveries.c.session_id == session_id)
        .where(message_deliveries.c.state == "queued")
        .where(message_deliveries.c.dedupe_key.is_distinct_from(f"quota:{session_id}"))
        .where(func.coalesce(message_deliveries.c.dedupe_key, "").not_like("quota-member:%"))
        .where(func.coalesce(message_deliveries.c.dedupe_key, "").not_like("closing_net:%"))
        .order_by(message_deliveries.c.priority != "p1", message_deliveries.c.submitted_at, message_deliveries.c.id)
        .limit(page_request.limit + 1)
        .offset(page_request.offset)
    )
    return page_result_from_limit_plus_one(
        [delivery_payload(dict(row)) for row in conn.execute(query).mappings()],
        page_request,
    )


def insert_turn(
    conn: Connection,
    *,
    turn_id: str,
    session_id: str,
    initial_delivery_id: str,
    state: str,
    backend: str,
    start_attempt_id: str | None = None,
    dispatch_text: str | None = None,
    now: str | None = None,
    delivery_ids: list[str] | None = None,
) -> dict[str, Any]:
    """``delivery_ids``: all that begin the Turn together, where they are more than the initial one."""
    rehydrate(conn, session_id)
    from storage.agent_session_rows import require_runnable_session

    require_runnable_session(session_id)
    timestamp = now or turn_now_iso()
    has_started = state in {"starting", "active"}
    resolved_attempt_id = start_attempt_id or new_attempt_id() if has_started else None
    resolved_dispatch_text = dispatch_text if has_started else None
    if has_started and resolved_dispatch_text is None:
        initial = get_delivery(conn, initial_delivery_id)
        resolved_dispatch_text = str((initial or {}).get("dispatch_text") or "")
    values = {
        "id": turn_id,
        "session_id": session_id,
        "initial_delivery_id": initial_delivery_id,
        "state": state,
        "backend": backend,
        "runtime_key": None,
        "runtime_turn_id": None,
        "native_turn_id": None,
        "start_attempt_id": resolved_attempt_id,
        "start_receipt_outcome": "accepted" if state == "active" else None,
        "start_receipt_json": (
            _canonical_json({"kind": "seeded_active"}) if state == "active" else "{}"
        ),
        "dispatch_text": resolved_dispatch_text,
        "dispatch_sha256": (
            _sha256_text(resolved_dispatch_text or "") if has_started else None
        ),
        "terminal_outcome": None,
        "settled_by": None,
        "terminal_evidence_kind": None,
        "terminal_evidence_json": turn_speech.snapshot(
            conn, session_id, backend, delivery_ids=delivery_ids or [initial_delivery_id],
            topic=initial_delivery_id.startswith(TOPIC_INPUT)) if has_started else "{}",
        "control_state": None,
        "control_mode": None,
        "control_attempt_id": None,
        "control_expected_native_turn_id": None,
        "control_receipt_outcome": None,
        "control_receipt_json": "{}",
        "control_successor_delivery_id": None,
        "control_successor_turn_id": None,
        "version": 1,
        "created_at": timestamp,
        "updated_at": timestamp,
        "started_at": timestamp if has_started else None,
        "terminal_at": None,
    }
    conn.execute(session_turns.insert().values(**values))
    _number_ahead(conn, values, initial_delivery_id)
    return values


def speak_as_before(conn: Connection, turn_id: str, before: Mapping[str, Any]) -> None:
    """A Turn its program has begun by itself goes on with the prompt and the shell of the one before, whatever the switch says
    by now. No input stands above it, so no news either."""
    conn.execute(session_turns.update().where(session_turns.c.id == turn_id).values(
        terminal_evidence_json=turn_speech.as_it_goes_on(dict(before))))


def _number_ahead(conn: Connection, turn: dict[str, Any] | None, delivery_id: str) -> None:
    """Vibey numbers his words when they come into its memory. Any other program that speaks reads them just once."""
    if not turn or turn["backend"] == "vibey" or _json_object(turn["terminal_evidence_json"]).get("speaks_by_send") is not True:
        return
    from storage import room_numbers, rooms

    row = get_delivery(conn, delivery_id)
    said = delivery_payload(row) if row else {}
    if said.get("platform") == "avibe" and (rooms.topic_of(row) or said.get("source") == "user"):
        room_numbers.reserve(conn, rooms.room_of(row), rooms.shown_id(str(row.get("message_id") or row["id"])))


def insert_delivery(
    conn: Connection,
    *,
    delivery_id: str,
    session_id: str,
    priority: str,
    state: str,
    snapshot: dict[str, Any],
    dispatch_text: str,
    dedupe_key: str | None = None,
    turn_id: str | None = None,
    current_attempt_id: str | None = None,
    current_attempt_kind: str | None = None,
    current_target_turn_id: str | None = None,
    current_expected_native_turn_id: str | None = None,
    current_receipt_outcome: str | None = None,
    current_receipt: dict[str, Any] | None = None,
    history_event: dict[str, Any] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    rehydrate(conn, session_id)
    from core import device_channel_release

    from storage.agent_session_rows import require_runnable_session

    require_runnable_session(session_id)
    # Waiting custody needs subsecond order even if the browser routes did
    # not start. Keep the released timestamp shape for unrelated submissions.
    from storage.browser_handover_receipts import parked_wait_exists

    timestamp = now or (
        turn_now_iso() if device_channel_release.browser_channel_enabled() or (
            snapshot.get("platform") == "avibe" and parked_wait_exists(conn, snapshot.get("session_id"))
        ) else utc_now_iso()
    )
    serialized_snapshot = _canonical_json(snapshot)
    history = {"version": 1, "events": []}
    if history_event:
        history["events"].append({"at": timestamp, **history_event})
    values = {
        "id": delivery_id,
        "session_id": session_id,
        "message_id": None,
        "priority": priority,
        "state": state,
        "snapshot_json": serialized_snapshot,
        "snapshot_sha256": _sha256_text(serialized_snapshot),
        "dispatch_text": dispatch_text,
        "dispatch_sha256": _sha256_text(dispatch_text),
        "dedupe_key": dedupe_key,
        "turn_id": turn_id,
        "turn_role": None,
        "turn_position": None,
        **({"room_id": snapshot["room_id"]} if snapshot.get("room_id") else {}),
        "current_attempt_id": current_attempt_id,
        "current_attempt_kind": current_attempt_kind,
        "current_target_turn_id": current_target_turn_id,
        "current_expected_native_turn_id": current_expected_native_turn_id,
        "current_receipt_outcome": current_receipt_outcome,
        "current_receipt_json": _canonical_json(current_receipt or {}),
        "current_attempt_opened_at": timestamp if current_attempt_id else None,
        "delivery_history_json": _canonical_json(history),
        "version": 1,
        "submitted_at": timestamp,
        "updated_at": timestamp,
        "materialized_at": None,
        "retired_at": None,
    }
    conn.execute(message_deliveries.insert().values(**values))
    target_room = values.get("room_id") or values.get("session_id")
    if target_room:
        from storage import empty_topic

        empty_topic.mark_non_empty(conn, str(target_room))
    from storage import seen_messages

    with seen_messages.aside(conn):
        seen_messages.arrived(conn, values, snapshot)
    return values


def enqueue_queued(
    conn: Connection,
    *,
    scope_id: str | None,
    session_id: str,
    text: str,
    dispatch_text: str | None = None,
    platform: str = "avibe",
    author: str = "user",
    source: str | None = "user",
    message_type: str | None = None,
    author_id: str | None = None,
    author_name: str | None = None,
    native_message_id: str | None = None,
    message_kind: str | None = None,
    metadata: dict[str, Any] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Persist one P3 submission without creating a transcript Message."""

    rehydrate(conn, session_id)
    delivery_id = new_delivery_id()
    row = insert_delivery(
        conn,
        delivery_id=delivery_id,
        session_id=session_id,
        priority="p3",
        state="queued",
        snapshot=message_snapshot(
            scope_id=scope_id,
            session_id=session_id,
            platform=platform,
            author=author,
            source=source,
            message_type=message_type,
            text=text,
            metadata=metadata,
            author_id=author_id,
            author_name=author_name,
            native_message_id=native_message_id,
            message_kind=message_kind,
        ),
        dispatch_text=text if dispatch_text is None else dispatch_text,
        dedupe_key=native_dedupe_key(
            platform,
            native_message_id,
            scope_id=scope_id,
        ),
        history_event={"kind": "submitted", "priority": "p3"},
        now=now,
    )
    return delivery_payload(row)


def cas_turn(
    conn: Connection,
    turn_id: str,
    *,
    expected_version: int,
    expected_states: Iterable[str],
    values: dict[str, Any],
) -> dict[str, Any] | None:
    next_values = {**values, "version": expected_version + 1, "updated_at": utc_now_iso()}
    if next_values.get("state") == "starting" and "started_at" not in next_values:
        next_values["started_at"] = turn_now_iso()
    result = conn.execute(
        update(session_turns)
        .where(session_turns.c.id == turn_id)
        .where(session_turns.c.version == expected_version)
        .where(session_turns.c.state.in_(tuple(expected_states)))
        .values(**next_values)
    )
    return get_turn(conn, turn_id) if result.rowcount == 1 else None


def record_turn_reply(conn: Connection, turn_id: str, text: str) -> bool:
    """Record the Run copy of a reply the dispatcher delivered for a live Turn.

    The Turn's last delivered reply is what a Turn that ends without a reply of its
    own settles with (``docs/plans/reply-and-turn-end.md``, rule 5). One upsert keyed
    by the Turn's id, guarded by the Turn being live: it lives in a table of its own,
    so it never bumps the Turn's ``version`` or takes part in ``cas_turn``, and a Turn
    that is no longer live keeps what it ended with.
    """

    live_turn = (
        select(
            session_turns.c.id,
            literal(text, type_=Text()),
            literal(utc_now_iso(), type_=String()),
        )
        .where(session_turns.c.id == turn_id)
        .where(session_turns.c.state.in_(TURN_OWNER_STATES))
    )
    statement = sqlite_insert(session_turn_replies).from_select(
        ["turn_id", "reply_text", "updated_at"], live_turn
    )
    statement = statement.on_conflict_do_update(
        index_elements=[session_turn_replies.c.turn_id],
        set_={
            "reply_text": statement.excluded.reply_text,
            "updated_at": statement.excluded.updated_at,
        },
    )
    return conn.execute(statement).rowcount == 1


def turn_last_reply(conn: Connection, turn_id: str) -> str | None:
    """The Run copy of the Turn's last delivered reply, None when it delivered none."""

    return conn.execute(
        select(session_turn_replies.c.reply_text).where(session_turn_replies.c.turn_id == turn_id)
    ).scalar_one_or_none()


def turn_has_native_output(conn: Connection, turn_id: str, *, include_boundary: bool = True) -> bool:
    """A Vibey tool can leave only a context result, not a mirrored tool trace."""
    return turn_last_reply(conn, turn_id) is not None or conn.execute(
        select(agent_events.c.id).where(
            agent_events.c.turn_id == turn_id,
            agent_events.c.event_type.in_(("tool_call", "tool_result", "silent_terminal") if include_boundary
                                          else ("tool_call", "tool_result")),
        ).limit(1)
    ).first() is not None or conn.execute(
        select(messages.c.id).where(
            literal_column(MESSAGE_TURN_ID_SQL) == turn_id,
            messages.c.context_seq.is_not(None), messages.c.author == "agent",
        ).limit(1)
    ).first() is not None


def cas_delivery(
    conn: Connection,
    delivery_id: str,
    *,
    expected_version: int,
    expected_states: Iterable[str],
    values: dict[str, Any],
    history_event: dict[str, Any] | None = None,
    inline_return: str | None = None,
    stopped_by: str | None = None,
    unsent: bool = False,
) -> dict[str, Any] | None:
    current = get_delivery(conn, delivery_id)
    if current is None or int(current["version"]) != expected_version:
        return None
    next_values = dict(values)
    if is_quota_row(current):
        if values.get("state") in ("accepted", "retired"):
            next_values["dedupe_key"] = None
        if current["state"] == "claimed" and values.get("state") == "queued":
            from storage.quota_continuations import body

            next_values.update(body(current))
    # All fallback paths (including a replaced target or retired generation)
    # converge here. A failed steer changes readiness, not a person's Bot priority.
    if (values.get("state") == "queued" and values.get("priority") == "p3"
            and current["priority"] == "p1" and _person_to_bot(conn, current)):
        next_values["priority"] = "p1"
    if history_event is not None:
        if next_values.get("state") == "retired" and history_event.get("kind") in ("retire", "start", "steer"):
            # A person's Stop of a proven unwritten start leaves an unsent input, and so does
            # a topic's that cannot start; archive, removal and old refusals do not.
            # The original POST handles its own refusal unless another request
            # already acknowledged this same reservation while the wake ran.
            refused = history_event.get("reason") in {
                "empty_or_invalid_reserved_submission", "invalid_input_before_fifo_claim", "invalid_input",
                "remote_chat_access_forbidden", "remote_project_access_forbidden",
                "remote_session_or_agent_not_found", "remote_agent_access_forbidden",
            } or history_event.get("outcome") in ("invalid_input", "refused")
            replayed = retryable_composer_rejection(history_event) and last_history_event(current).get("kind") == "web_replay"
            if (unsent or refused or replayed) and is_web_composer_input(current):
                receipt = history_event.get("receipt") if isinstance(history_event.get("receipt"), dict) else {}
                denials = receipt.get("denials") or (receipt.get("details") if isinstance(receipt.get("details"), dict) else {}).get("denials")
                cause = getattr(history_event.get("reason") or (denials.get(delivery_id) if isinstance(denials, dict) else None), "unsent_reason", None)
                history_event = {**history_event, "web_unsent": True, **({"unsent_reason": cause} if cause else {})}
        next_values["delivery_history_json"] = _append_history_value(
            current.get("delivery_history_json"),
            history_event,
        )
    next_values.update(version=expected_version + 1, updated_at=utc_now_iso())
    result = conn.execute(
        update(message_deliveries)
        .where(message_deliveries.c.id == delivery_id)
        .where(message_deliveries.c.version == expected_version)
        .where(message_deliveries.c.state.in_(tuple(expected_states)))
        .values(**next_values)
    )
    if (result.rowcount == 1 and values.get('state') in ('retired', 'reserved')
            and revision_replies.FACTS in (current.get('delivery_history_json') or '')):
        revision_replies.transition(conn, current, values['state'], history_event or {})
    if (result.rowcount == 1 and current["state"] == "queued" and values.get("state") == "retired"
            and current.get("dedupe_key") == f"quota:{current['session_id']}"):
        from storage.quota_callers import stop

        stop(conn, current, inline_return=inline_return, stopped_by=stopped_by)
    if result.rowcount == 1 and values.get("state") == "retired":
        from storage import seen_messages

        with seen_messages.aside(conn):
            seen_messages.taken_back(conn, current)
    return get_delivery(conn, delivery_id) if result.rowcount == 1 else None


def open_start_attempt(
    conn: Connection,
    delivery_id: str,
    *,
    expected_version: int,
    turn_id: str,
    attempt_id: str,
) -> dict[str, Any] | None:
    turn = get_turn(conn, turn_id)
    delivery = get_delivery(conn, delivery_id)
    if turn is None or delivery is None or turn["state"] != "starting":
        return None
    if turn.get("initial_delivery_id") != delivery_id:
        return None
    updated_turn = cas_turn(
        conn,
        turn_id,
        expected_version=int(turn["version"]),
        expected_states=("starting",),
        values={
            "start_attempt_id": attempt_id,
            "dispatch_text": str(delivery.get("dispatch_text") or ""),
            "dispatch_sha256": _sha256_text(str(delivery.get("dispatch_text") or "")),
        },
    )
    if updated_turn is None:
        return None
    return cas_delivery(
        conn,
        delivery_id,
        expected_version=expected_version,
        expected_states=("reserved", "queued", "interrupt_waiting"),
        values={
            "state": "claimed",
            "turn_id": turn_id,
            "turn_role": "initial",
            "turn_position": 0,
            "current_attempt_id": None,
            "current_attempt_kind": None,
            "current_target_turn_id": None,
            "current_expected_native_turn_id": None,
            "current_receipt_outcome": None,
            "current_receipt_json": "{}",
            "current_attempt_opened_at": utc_now_iso(),
        },
        history_event={"kind": "start", "attempt_id": attempt_id, "turn_id": turn_id, "outcome": "opened"},
    )


def claim_start_batch(
    conn: Connection,
    *,
    turn_id: str,
    session_id: str,
    backend: str,
    deliveries: list[dict[str, Any]],
    dispatch_text: str,
    attempt_id: str | None = None,
) -> dict[str, Any]:
    """Claim one ordered Delivery segment for exactly one native start."""

    if not deliveries:
        raise ValueError("a Turn requires at least one Delivery")
    resolved_attempt_id = attempt_id or new_attempt_id()
    turn = insert_turn(
        conn,
        turn_id=turn_id,
        session_id=session_id,
        initial_delivery_id=str(deliveries[0]["id"]),
        state="starting",
        backend=backend,
        start_attempt_id=resolved_attempt_id,
        dispatch_text=dispatch_text,
        delivery_ids=[str(delivery["id"]) for delivery in deliveries],
    )
    claimed: list[dict[str, Any]] = []
    for position, delivery in enumerate(deliveries):
        # The quota owner has an inert parked snapshot. Commit its rendered
        # fact and hashes only together with the claim, never as queued text.
        rendered = {}
        if delivery.get("dedupe_key") == f"quota:{session_id}":
            rendered = {key: delivery[key] for key in ("snapshot_json", "snapshot_sha256", "dispatch_text", "dispatch_sha256")}
        row = cas_delivery(
            conn,
            str(delivery["id"]),
            expected_version=int(delivery["version"]),
            expected_states=("reserved", "queued", "interrupt_waiting"),
            values={
                **rendered,
                "state": "claimed",
                "turn_id": turn_id,
                "turn_role": "initial",
                "turn_position": position,
                "current_attempt_id": None,
                "current_attempt_kind": None,
                "current_target_turn_id": None,
                "current_expected_native_turn_id": None,
                "current_receipt_outcome": None,
                "current_receipt_json": "{}",
                "current_attempt_opened_at": None,
            },
            history_event={
                "kind": "start",
                "attempt_id": resolved_attempt_id,
                "turn_id": turn_id,
                "position": position,
                "outcome": "claimed",
                **({"continue_context": True} if delivery.get("continue_context") else {}),
                **({"continued_person_input": True} if delivery.get("continued_person_input") else {}),
            },
        )
        if row is None:
            raise RuntimeError("Delivery batch claim lost after writer reservation")
        claimed.append(row)
    if any(_is_new_work(conn, row) for row in claimed):
        release_parked_inputs(conn, session_id, turn_id=turn_id)
    return {"turn": turn, "deliveries": claimed}


def activate_waiting_successor(
    conn: Connection,
    *,
    turn: dict[str, Any],
    delivery: dict[str, Any],
) -> dict[str, Any] | None:
    if (
        turn.get("state") != "waiting"
        or delivery.get("state") != "interrupt_waiting"
        or delivery.get("turn_id") != turn.get("id")
    ):
        return None
    attempt_id = new_attempt_id()
    dispatch_text = str(delivery.get("dispatch_text") or "")
    started = cas_turn(
        conn,
        str(turn["id"]),
        expected_version=int(turn["version"]),
        expected_states=("waiting",),
        values={
            "state": "starting",
            "start_attempt_id": attempt_id,
            "start_receipt_outcome": None,
            "start_receipt_json": "{}",
            "terminal_evidence_json": turn_speech.snapshot(
                conn, turn['session_id'], turn['backend'], delivery_ids=[turn['initial_delivery_id']],
                topic=turn['initial_delivery_id'].startswith(TOPIC_INPUT)),
            "dispatch_text": dispatch_text,
            "dispatch_sha256": _sha256_text(dispatch_text),
        },
    )
    if started is None:
        return None
    _number_ahead(conn, started, str(delivery["id"]))
    if _is_new_work(conn, delivery):
        release_parked_inputs(conn, str(turn["session_id"]), turn_id=str(turn["id"]))
    claimed = cas_delivery(
        conn,
        str(delivery["id"]),
        expected_version=int(delivery["version"]),
        expected_states=("interrupt_waiting",),
        values={"state": "claimed"},
        history_event={
            "kind": "start",
            "attempt_id": attempt_id,
            "turn_id": turn["id"],
            "position": 0,
            "outcome": "claimed_after_interrupt",
        },
    )
    if claimed is None:
        raise RuntimeError("waiting successor Delivery claim lost")
    return started


def open_steer_attempt(
    conn: Connection,
    delivery_id: str,
    *,
    expected_version: int,
    turn_id: str,
    attempt_id: str,
    expected_native_turn_id: str,
    leads: bool = True,
) -> dict[str, Any] | None:
    current = get_delivery(conn, delivery_id)
    if (
        current is not None
        and current.get("state") == "pending_steer"
        and current.get("current_attempt_id") != attempt_id
    ):
        return None
    opened = cas_delivery(
        conn,
        delivery_id,
        expected_version=expected_version,
        expected_states=("reserved", "queued", "pending_steer"),
        values={
            "state": "steering",
            "current_attempt_id": attempt_id,
            "current_attempt_kind": "steer",
            "current_target_turn_id": turn_id,
            "current_expected_native_turn_id": expected_native_turn_id,
            "current_receipt_outcome": None,
            "current_receipt_json": "{}",
            "current_attempt_opened_at": turn_now_iso(),  # Its Message is placed by it.
        },
        history_event={
            "kind": "steer",
            "attempt_id": attempt_id,
            "turn_id": turn_id,
            "expected_native_turn_id": expected_native_turn_id,
            "outcome": "opened",
        },
    )
    if opened and leads:  # The first of a batch becomes the Message.
        _number_ahead(conn, get_turn(conn, turn_id), delivery_id)
    return opened


def open_steer_attempt_batch(
    conn: Connection,
    *,
    deliveries: list[dict[str, Any]],
    turn_id: str,
    attempt_id: str,
    expected_native_turn_id: str,
) -> list[dict[str, Any]]:
    """Claim one ordered queue segment for one native steer call."""

    claimed: list[dict[str, Any]] = []
    for delivery in deliveries:
        saved = open_steer_attempt(
            conn,
            str(delivery["id"]),
            expected_version=int(delivery["version"]),
            turn_id=turn_id,
            attempt_id=attempt_id,
            expected_native_turn_id=expected_native_turn_id,
            leads=delivery is deliveries[0],
        )
        if saved is None:
            raise RuntimeError("Delivery steer batch claim lost after writer reservation")
        claimed.append(saved)
    return claimed


def open_pending_steer_batch(
    conn: Connection,
    *,
    deliveries: list[dict[str, Any]],
    turn_id: str,
    attempt_id: str,
) -> list[dict[str, Any]]:
    pending: list[dict[str, Any]] = []
    for delivery in deliveries:
        saved = cas_delivery(
            conn,
            str(delivery["id"]),
            expected_version=int(delivery["version"]),
            expected_states=("reserved", "queued"),
            values={
                "state": "pending_steer",
                "current_attempt_id": attempt_id,
                "current_attempt_kind": "steer",
                "current_target_turn_id": turn_id,
                "current_expected_native_turn_id": None,
                "current_receipt_outcome": None,
                "current_receipt_json": "{}",
                "current_attempt_opened_at": utc_now_iso(),
            },
            history_event={
                "kind": "steer",
                "attempt_id": attempt_id,
                "turn_id": turn_id,
                "outcome": "pending_native_identity",
            },
        )
        if saved is None:
            raise RuntimeError("Delivery pending-steer batch claim lost")
        pending.append(saved)
    return pending


def bind_native_start(
    conn: Connection,
    turn_id: str,
    *,
    expected_version: int,
    runtime_key: str | None,
    runtime_turn_id: str | None,
    native_turn_id: str | None,
    execution: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Accept a native start. Record its route, plus the full restart request for Vibey.

    A Turn rerun after a restart keeps its restart streak and recorded execution across
    its rebind (``vibey-restart-auto-resume.md``).
    """
    turn = get_turn(conn, turn_id)
    if turn is None:
        return None
    for column, observed in (
        ("runtime_key", runtime_key),
        ("runtime_turn_id", runtime_turn_id),
        ("native_turn_id", native_turn_id),
    ):
        persisted = str(turn.get(column) or "").strip()
        candidate = str(observed or "").strip()
        if persisted and candidate and persisted != candidate:
            return None
    receipt = _carried_receipt(turn)
    if execution:
        if turn["backend"] == "vibey":
            receipt["vibey_execution"] = dict(execution)
        elif (turn["backend"] in ("claude", "opencode") and receipt.get("restart_streak")
              and not turn["runtime_turn_id"] and not turn["native_turn_id"]):
            # The first bind after rotation owns a new wire input and writer.
            # A duplicate bind within that generation may not change either.
            receipt["run_route"] = dict(execution)
        else:
            receipt.setdefault("run_route", dict(execution))
    bound = cas_turn(
        conn,
        turn_id,
        expected_version=expected_version,
        expected_states=("starting", "active"),
        values={
            "state": "active",
            "runtime_key": runtime_key or turn.get("runtime_key"),
            "runtime_turn_id": runtime_turn_id or turn.get("runtime_turn_id"),
            "native_turn_id": native_turn_id or turn.get("native_turn_id"),
            "start_receipt_outcome": "accepted",
            "start_receipt_json": _canonical_json({"kind": "native_start", **receipt}),
            "started_at": turn.get("started_at") or turn_now_iso(),
        },
    )
    if bound and turn["backend"] != "vibey" and turn["state"] == "starting":
        from storage.person_stop import accepted

        accepted(conn, bound)
    return bound


#: Start-receipt keys of a Turn rerun in place after restarts: the restarts in a row
#: that cut it, and the context sequence of the last model response then committed.
NATIVE_RESTART_BACKENDS = frozenset({"codex", "antigravity", "claude", "opencode"})
RESTART_BACKENDS = NATIVE_RESTART_BACKENDS | {"vibey"}
RESTART_STREAK_KEYS = ("restart_streak", "restart_response_seq", "restart_process")


def _start_receipt(turn: dict[str, Any]) -> dict[str, Any]:
    return _json_object(turn.get("start_receipt_json"))


def leftover_since(turn: dict[str, Any]) -> str | None:
    if turn.get("backend") != "claude" or turn["state"] != "active":
        return None
    since = _start_receipt(turn).get("leftover_since")
    return since if isinstance(since, str) and since else None


def set_leftover(conn: Connection, turn: dict[str, Any], live: bool) -> bool:
    receipt = _start_receipt(turn)
    if live:
        receipt["leftover_since"] = leftover_since(turn) or utc_now_iso()
    else:
        receipt.pop("leftover_since", None)
    return bool(cas_turn(conn, turn["id"], expected_version=turn["version"], expected_states=("active",),
                         values={"start_receipt_json": _canonical_json(receipt)}))


def record_claude_thread(conn: Connection, turn_id: str, primary: str, thread: str) -> None:
    """The first input of a new conversation learns its thread at SDK init."""
    turn = get_turn(conn, turn_id)
    if not turn or turn["backend"] != "claude" or turn["state"] != "active":
        return
    receipt = _start_receipt(turn)
    route = receipt.get("run_route")
    if (not primary or not thread or not isinstance(route, dict) or route.get("claude_input") != primary
            or route.get("thread_id") or not route.get("claude_writer")):
        return
    route["thread_id"] = thread
    cas_turn(conn, turn_id, expected_version=turn["version"], expected_states=("active",),
             values={"start_receipt_json": _canonical_json(receipt)})


def record_acp_evidence(conn: Connection, turn_id: str, native: str, owner: dict | None) -> None:
    turn = get_turn(conn, turn_id)
    if (not turn or turn["backend"] != "antigravity" or turn["state"] != "active"
            or turn["native_turn_id"] != native):
        return
    receipt = _start_receipt(turn)
    if owner is not None and "acp_owner" in receipt:
        return  # A late notification must not reopen a returned prompt.
    receipt["acp_owner"] = owner
    if not cas_turn(conn, turn_id, expected_version=turn["version"], expected_states=("active",),
                    values={"start_receipt_json": _canonical_json(receipt)}):
        raise RuntimeError("ACP receipt no longer current")


def acp_result_recorded(conn: Connection, turn: dict[str, Any]) -> bool:
    return bool(conn.scalar(text(
        'SELECT 1 FROM messages INDEXED BY ix_messages_turn_id '
        f'WHERE ({MESSAGE_TURN_ID_SQL}) = :turn AND session_id = :session '
        "AND author = 'agent' AND type = 'result' LIMIT 1"
    ), {'turn': turn['id'], 'session': turn['session_id']}))


def interrupted_acp_owner(turn: dict[str, Any], thread: str) -> dict | None:
    owner = _start_receipt(turn).get("acp_owner")
    if isinstance(owner, dict) and str(turn["native_turn_id"]).startswith(f"antigravity:{thread}:"):
        return owner
    return None


def restart_receipt(turn: dict[str, Any]) -> dict[str, Any]:
    """The restart streak a Turn's start receipt carries, if it was rerun after a restart."""
    receipt = _start_receipt(turn)
    return {key: receipt[key] for key in RESTART_STREAK_KEYS if key in receipt}


def recorded_execution(turn: dict[str, Any]) -> dict[str, Any]:
    """Selection at acceptance; Vibey records its full request, native adapters their route."""
    execution = _start_receipt(turn).get("vibey_execution" if turn.get("backend", "vibey") == "vibey" else "run_route")
    return dict(execution) if isinstance(execution, dict) else {}


def _carried_receipt(turn: dict[str, Any]) -> dict[str, Any]:
    receipt = _start_receipt(turn)
    keys = (*RESTART_STREAK_KEYS, "vibey_execution", "run_route", "acp_owner", "leftover_since")
    return {key: receipt[key] for key in keys if key in receipt}


def rotate_restart_generation(
    conn: Connection,
    turn_id: str,
    *,
    expected_version: int,
    streak: int,
    response_seq: int | None,
    process: str | None = None,
) -> dict[str, Any] | None:
    """Release an accepted Turn from the runtime generation a restart killed, to rerun it.

    The Turn keeps its accepted start; the dead process's runtime and native ids are
    cleared so the rerun's native start binds this process's, and the start receipt
    records the restart streak (``vibey-restart-auto-resume.md`` item 6).
    """
    turn = get_turn(conn, turn_id)
    if (
        turn is None
        or turn["state"] != "active"
        or turn.get("start_receipt_outcome") != "accepted"
        or int(turn["version"]) != expected_version
    ):
        return None
    receipt = _start_receipt(turn)
    receipt.pop("acp_owner", None)
    receipt.pop("leftover_since", None)
    receipt.update({"restart_streak": streak, "restart_response_seq": response_seq, "restart_process": process})
    return cas_turn(
        conn,
        turn_id,
        expected_version=expected_version,
        expected_states=("active",),
        values={
            "runtime_key": None,
            "runtime_turn_id": None,
            "native_turn_id": None,
            "start_receipt_json": _canonical_json(receipt),
        },
    )


def rebind_restored_native_generation(
    conn: Connection,
    turn_id: str,
    *,
    expected_version: int,
    expected_native_turn_id: str,
    restored_native_turn_id: str,
) -> dict[str, Any] | None:
    """Rotate one restored runtime generation and every unresolved exact target."""

    turn = get_turn(conn, turn_id)
    if (
        turn is None
        or turn["state"] != "active"
        or turn.get("start_receipt_outcome") != "accepted"
        or int(turn["version"]) != expected_version
        or str(turn.get("native_turn_id") or "") != expected_native_turn_id
        or not restored_native_turn_id
        or restored_native_turn_id == expected_native_turn_id
    ):
        return None
    turn_values: dict[str, Any] = {"native_turn_id": restored_native_turn_id}
    if (
        turn.get("control_state")
        in {"pending", "interrupting", "waiting_terminal", "reconciling"}
        and str(turn.get("control_expected_native_turn_id") or "")
        == expected_native_turn_id
    ):
        turn_values["control_expected_native_turn_id"] = restored_native_turn_id
    rebound = cas_turn(
        conn,
        turn_id,
        expected_version=expected_version,
        expected_states=("active",),
        values=turn_values,
    )
    if rebound is None:
        return None

    attempts = list(
        conn.execute(
            select(message_deliveries).where(
                message_deliveries.c.current_target_turn_id == turn_id,
                message_deliveries.c.state.in_(("steering", "reconciling_steer")),
                message_deliveries.c.current_expected_native_turn_id
                == expected_native_turn_id,
            )
        ).mappings()
    )
    for attempt in attempts:
        saved = cas_delivery(
            conn,
            str(attempt["id"]),
            expected_version=int(attempt["version"]),
            expected_states=(str(attempt["state"]),),
            values={
                "current_expected_native_turn_id": restored_native_turn_id,
            },
            history_event={
                "kind": "native_generation_rebind",
                "attempt_id": attempt.get("current_attempt_id"),
                "turn_id": turn_id,
                "previous_native_turn_id": expected_native_turn_id,
                "restored_native_turn_id": restored_native_turn_id,
            },
        )
        if saved is None:
            raise RuntimeError("restored native generation lost a Delivery attempt CAS")
    return rebound


def mark_start_unknown(
    conn: Connection,
    turn_id: str,
    *,
    expected_version: int,
    receipt: dict[str, Any],
) -> dict[str, Any] | None:
    return cas_turn(
        conn,
        turn_id,
        expected_version=expected_version,
        expected_states=("starting",),
        values={
            "start_receipt_outcome": "unknown",
            "start_receipt_json": _canonical_json(receipt),
        },
    )


def _verified_snapshot(delivery: dict[str, Any]) -> dict[str, Any]:
    snapshot_json = str(delivery.get("snapshot_json") or "")
    if not snapshot_json or _sha256_text(snapshot_json) != delivery.get("snapshot_sha256"):
        raise RuntimeError("Delivery snapshot integrity check failed")
    snapshot = _json_object(snapshot_json)
    required = {"session_id", "platform", "author", "type", "content_json", "metadata_json"}
    if not required <= set(snapshot):
        raise RuntimeError("Delivery snapshot is incomplete")
    return snapshot


def _record_run_route(conn, turn, members):
    # A steer joins the original Turn even if the Session's selection has changed.
    # Every member of a merged batch has its own Delivery, unlike its shared Message.
    receipt = _start_receipt(turn)
    route = receipt.get("run_route") or receipt.get("vibey_execution")
    if not isinstance(route, dict) or not route.get("model"):
        return
    try:
        with optional_step(conn):
            conn.execute(update(agent_runs).where(
                agent_runs.c.delivery_id.in_([row["id"] for row in members]),
            ).values(model=route["model"], reasoning_effort=route.get("reasoning_effort")))
    except StepFailed:
        logging.getLogger(__name__).warning("Run attribution unavailable for Turn=%s", turn["id"])


def _insert_message(
    conn: Connection,
    *,
    message_id: str,
    snapshot: dict[str, Any],
    members: list[dict[str, Any]],
    turn: dict[str, Any],
    accepted_at: str,
) -> tuple[str, ...] | None:
    from storage.context_boundary import stamp_message
    from storage.messages_service import canonical_message_timestamp, stored_content

    existing = conn.execute(select(messages).where(messages.c.id == message_id)).mappings().first()
    normalized_accepted_at = canonical_message_timestamp(accepted_at)
    normalized_created_at = canonical_message_timestamp(
        snapshot.get("created_at") or accepted_at
    )
    assert normalized_accepted_at is not None
    assert normalized_created_at is not None
    # Accepted Deliveries discard their snapshot once the Message exists. Preserve
    # its host-classified kind so a later Turn decision can distinguish a typed steer
    # from a forward, quick reply, or edit, without guessing from its body.
    metadata_json = snapshot["metadata_json"]
    facts = []
    if snapshot.get("author") == "user" and "message_kind" in snapshot:
        metadata = _json_object(metadata_json)
        metadata.pop(revision_replies.FACTS, None)
        facts = revision_replies.member_keys(members)
        if facts:
            metadata[revision_replies.FACTS] = facts
        metadata[_ACCEPTED_MESSAGE_KIND_KEY] = normalize_message_kind(snapshot["message_kind"])
        metadata_json = _canonical_json(metadata)
    values = {
        "id": message_id,
        "scope_id": snapshot.get("scope_id"),
        "session_id": snapshot["session_id"],
        "platform": snapshot["platform"],
        "author": snapshot["author"],
        "type": snapshot["type"],
        "author_id": snapshot.get("author_id"),
        "author_name": snapshot.get("author_name"),
        "source": snapshot.get("source"),
        "native_message_id": snapshot.get("native_message_id"),
        "parent_native_message_id": snapshot.get("parent_native_message_id"),
        "content_text": snapshot.get("content_text"),
        "content_json": snapshot["content_json"],
        "metadata_json": metadata_json,
        "created_at": normalized_created_at,
        "updated_at": normalized_accepted_at,
        "delivered_at": normalized_accepted_at,
        "read_at": snapshot.get("read_at"),
    }
    # A continuation needs a real accepted input for execution, but it isn't
    # visible progress. Keep the display translation separate from model text.
    if message_id.startswith("~quota_") and is_quota_row(members[0]):
        # A released input kind is required by Vibey's unconsumed-input
        # index and by older transcript readers after downgrade. Keep only
        # its display order behind the anchor until there is real progress.
        from storage import quota_episode

        values.update(type="agent_initiated", content_text=None, created_at=normalized_accepted_at,
                      delivered_at=quota_episode.trial_order(conn, snapshot["session_id"]) or normalized_accepted_at)
    # Keep the hashed snapshot and dispatch payload intact, and compact against
    # the final content_text column (hidden ~quota_ continuations set it to
    # None and keep their display label in content_json["text"] for promotion).
    # On retry a released writer may already have stored uncompacted JSON.
    if existing is None or existing["content_json"] != values["content_json"]:
        content = _json_object(values["content_json"])
        if "text" in content:
            values["content_json"] = _canonical_json(stored_content(content, values["content_text"]))
    if existing is None:
        conn.execute(messages.insert().values(**values))
        from storage import room_numbers

        # The person remembers this row. In a topic, what is shown there is its own row, written with it.
        # What a reset puts back is read again, not said again.
        room = snapshot.get("room_id") if values["type"] != "agent_initiated" else None
        shown = {**values, "id": shown_id(message_id), "session_id": room, "native_message_id": None} if room else values
        if room:
            conn.execute(messages.insert().values(**shown))
        room_numbers.record(conn, shown)
        stamp_message(conn, snapshot["session_id"], message_id)
        if snapshot.get("source") == "harness":
            _record_run_route(conn, turn, members)
        from storage.session_delegations import record_accepted_exchange

        record_accepted_exchange(conn, message_id=message_id, snapshot=snapshot, at=normalized_accepted_at)
        if facts:
            return revision_replies.materialize(conn, shown["session_id"], facts, shown["id"], normalized_accepted_at)
        return
    # Older materialized Messages did not store the kind. Do not rewrite them
    # or treat a retried materialization as an identity collision for that alone.
    if _ACCEPTED_MESSAGE_KIND_KEY not in _json_object(existing["metadata_json"]):
        values["metadata_json"] = snapshot["metadata_json"]
    immutable = tuple(key for key in values if key not in {"updated_at", "delivered_at"})
    if any(existing[key] != values[key] for key in immutable):
        raise RuntimeError("Delivery Message identity collided with different content")


def initial_as_written(conn: Connection, turn_id: str) -> dict[str, Any]:
    """A claimed Turn's input as its Message will have it. Acceptance merges some lines and says others in the system's name."""
    return _merged_initial_snapshot([dict(row) for row in conn.execute(
        select(message_deliveries)
        .where(message_deliveries.c.turn_id == turn_id, message_deliveries.c.turn_role == "initial")
        .order_by(message_deliveries.c.turn_position, message_deliveries.c.id)
    ).mappings()])


def _merged_initial_snapshot(deliveries: list[dict[str, Any]]) -> dict[str, Any]:
    snapshots = [_verified_snapshot(delivery) for delivery in deliveries]
    if continues_context(deliveries[0]):
        return _continuation_snapshot(snapshots[0])
    expected_identity = message_merge_identity(snapshots[0])
    if any(message_merge_identity(snapshot) != expected_identity for snapshot in snapshots[1:]):
        raise RuntimeError("Delivery batch contains incompatible Message identities")
    first = dict(snapshots[0])
    first["created_at"] = deliveries[0]["submitted_at"]
    contents = [_json_object(snapshot.get("content_json")) for snapshot in snapshots]
    # The carry line is model input only; the Web labels a carried row from its
    # ``turn_carry`` metadata in the reader's language.
    texts = [str(snapshot.get("content_text") or "") for snapshot in snapshots]
    visible_text = "\n".join(text for text in texts if text)
    attachments = [
        attachment
        for content in contents
        for attachment in (content.get("attachments") or [])
    ]
    merged_content = dict(contents[0])
    if visible_text:
        merged_content["text"] = visible_text
    elif "text" in merged_content:
        merged_content.pop("text", None)
    if attachments:
        merged_content["attachments"] = attachments
    metadata = _json_object(first.get("metadata_json"))
    web_push_user_keys: list[str] = []
    authorization_contexts: dict[str, dict[str, Any]] = {}
    for snapshot in snapshots:
        snapshot_metadata = _json_object(snapshot.get("metadata_json"))
        values = [snapshot_metadata.get(WEB_PUSH_USER_KEY_METADATA)]
        plural = snapshot_metadata.get(WEB_PUSH_USER_KEYS_METADATA)
        if isinstance(plural, list):
            values.extend(plural)
        for value in values:
            key = str(value or "").strip()
            if key and key not in web_push_user_keys:
                web_push_user_keys.append(key)
        raw_contexts = snapshot_metadata.get(WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA)
        if isinstance(raw_contexts, list):
            for raw_context in raw_contexts:
                if not isinstance(raw_context, dict):
                    continue
                user_key = str(raw_context.get("user_key") or "").strip()
                if user_key:
                    authorization_contexts[user_key] = raw_context
    metadata.pop(WEB_PUSH_USER_KEY_METADATA, None)
    metadata.pop(WEB_PUSH_USER_KEYS_METADATA, None)
    if len(web_push_user_keys) == 1:
        metadata[WEB_PUSH_USER_KEY_METADATA] = web_push_user_keys[0]
    elif web_push_user_keys:
        metadata[WEB_PUSH_USER_KEYS_METADATA] = web_push_user_keys
    filtered_contexts = [
        context
        for user_key, context in authorization_contexts.items()
        if user_key in web_push_user_keys
    ]
    if filtered_contexts:
        metadata[WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA] = filtered_contexts
    else:
        metadata.pop(WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA, None)
    if len(deliveries) > 1 and not is_quota_row(deliveries[0]):
        metadata["merged_delivery_ids"] = [str(delivery["id"]) for delivery in deliveries]
        # Acceptance drops each Delivery's own snapshot, so the Message keeps every merged
        # Harness input's sender facts: a restart renders the batch's ``[Harness: ...]``
        # line from them, one source per body, as the live dispatch did.
        harness_sources = [
            {key: spec[key] for key in HARNESS_SOURCE_FIELDS if spec.get(key) is not None}
            for spec in (
                ((_json_object(snapshot.get("metadata_json")).get("scheduled_provenance") or {}).get(
                    "platform_specific"
                ))
                for snapshot in snapshots
                if snapshot.get("source") == "harness"
            )
            if isinstance(spec, dict)
        ]
        if harness_sources:
            metadata["merged_harness_sources"] = harness_sources
        native_ids = [
            str(snapshot.get("native_message_id") or "")
            for snapshot in snapshots
            if str(snapshot.get("native_message_id") or "")
        ]
        if native_ids:
            metadata["merged_native_message_ids"] = native_ids
    metadata.pop(revision_replies.FACTS, None)
    first["content_text"] = visible_text or None
    first["content_json"] = _canonical_json(merged_content)
    first["metadata_json"] = _canonical_json(metadata)
    return first


def claimed_workbench_message_payload(
    conn: Connection,
    turn_id: str,
) -> dict[str, Any] | None:
    """Project one claimed Web batch exactly as native acceptance will merge it."""

    deliveries = initial_deliveries_for_turn(conn, turn_id)
    if not deliveries or any(delivery["state"] != "claimed" for delivery in deliveries):
        return None
    snapshot = _merged_initial_snapshot(deliveries)
    if not (
        snapshot.get("platform") == "avibe"
        and snapshot.get("author") == "user"
        and snapshot.get("type") == "user"
        and snapshot.get("source") == "user"
    ):
        return None
    return _delivery_payload_from_snapshot(deliveries[0], snapshot)


def _speech_accepted(conn, turn, rows) -> None:
    """What stood before this input is its own now: what waited for it, and what of the last slip was not kept."""
    if _json_object(turn.get("terminal_evidence_json")).get("slip") is True and turn.get("state") != "terminal":
        from core import closing_slip
        from storage import matters

        ids = [str(row["id"]) for row in rows]
        with matters.aside(conn, turn["session_id"]):  # The input is what counts.
            matters.take_over(conn, turn["session_id"], ids, rows[0]["message_id"])
            closing_slip.told_with(conn, turn["session_id"], rows[0]["message_id"])


def _materialize_browser_custody(conn, turn, rows):
    from storage.browser_handover_receipts import materialize

    materialize(conn, turn, rows)


def materialize_start_acceptance(
    conn: Connection,
    *,
    turn_id: str,
    evidence: dict[str, Any],
    handed_at: str | None = None,
) -> list[dict[str, Any]]:
    """``handed_at``: when the program had the input. This record can be later than its answer, which must stand below it."""
    turn = get_turn(conn, turn_id)
    if turn is None or turn["state"] not in {"starting", "active", "terminal"}:
        return []
    if turn.get("start_receipt_outcome") != "accepted":
        return []
    rows = [
        dict(row)
        for row in conn.execute(
            select(message_deliveries)
            .where(message_deliveries.c.turn_id == turn_id)
            .where(message_deliveries.c.turn_role == "initial")
            .order_by(message_deliveries.c.turn_position, message_deliveries.c.id)
        ).mappings()
    ]
    if not rows:
        raise RuntimeError("active Turn has no initial Delivery batch")
    if all(row["state"] == "accepted" for row in rows):
        _materialize_browser_custody(conn, turn, rows)
        return rows
    if any(row["state"] != "claimed" for row in rows):
        raise RuntimeError("initial Delivery batch is only partially materialized")
    message_id = str(turn["initial_delivery_id"])
    accepted_at = handed_at or turn["started_at"] or turn_now_iso()
    snapshot = _merged_initial_snapshot(rows)
    successors = _insert_message(
        conn,
        message_id=message_id,
        snapshot=snapshot,
        members=rows,
        turn=turn,
        accepted_at=accepted_at,
    )
    accepted: list[dict[str, Any]] = []
    for row in rows:
        saved = cas_delivery(
            conn,
            str(row["id"]),
            expected_version=int(row["version"]),
            expected_states=("claimed",),
            values={
                "state": "accepted",
                "message_id": message_id,
                "snapshot_json": None,
                "dispatch_text": None,
                "materialized_at": accepted_at,
                "current_attempt_id": None,
                "current_attempt_kind": None,
                "current_target_turn_id": None,
                "current_expected_native_turn_id": None,
                "current_receipt_outcome": None,
                "current_receipt_json": "{}",
                "current_attempt_opened_at": None,
            },
            history_event={
                "kind": "start",
                **(turn_speech.take_transition(conn, turn) if row['id'] == message_id else {}),
                "attempt_id": turn.get("start_attempt_id"),
                **_carry_envelope(row),
                **_batch_member(conn, row, rows, turn_id=turn_id),
                "turn_id": turn_id,
                "outcome": "accepted",
                "evidence": evidence,
            },
        )
        if saved is None:
            raise RuntimeError("initial Delivery materialization CAS lost")
        accepted.append(saved)
        conn.execute(
            update(show_session_events)
            .where(show_session_events.c.delivery_id == str(row["id"]))
            .where(show_session_events.c.message_id.is_(None))
            .values(message_id=shown_id(message_id))
        )
    from storage import seen_messages

    with seen_messages.aside(conn):
        seen_messages.accepted(conn, accepted, message_id, began=turn["created_at"] if turn["backend"] != "vibey" else None)
    _speech_accepted(conn, turn, accepted)
    _materialize_browser_custody(conn, turn, accepted)
    if successors:
        accepted[0]['_successors'] = successors
    return accepted


def materialize_acceptance(
    conn: Connection,
    *,
    delivery_id: str,
    expected_attempt_id: str | None,
    turn_id: str,
    evidence: dict[str, Any],
) -> dict[str, Any] | None:
    delivery = get_delivery(conn, delivery_id)
    if delivery is None:
        return None
    if delivery["state"] == "accepted":
        if delivery.get("message_id") == delivery_id and delivery.get("turn_id") == turn_id:
            if conn.execute(select(messages.c.id).where(messages.c.id == delivery_id)).scalar_one_or_none() is None:
                raise RuntimeError("accepted Delivery is missing its Message")
            return delivery
        return None
    if expected_attempt_id is not None and delivery.get("current_attempt_id") != expected_attempt_id:
        return None
    target_turn_id = str(delivery.get("current_target_turn_id") or "")
    if target_turn_id != turn_id:
        return None
    target_turn = get_turn(conn, turn_id)
    if (
        target_turn is None
        or target_turn["session_id"] != delivery["session_id"]
    ):
        return None
    snapshot = _verified_snapshot(delivery)
    now = turn_now_iso()
    position = int(
        conn.execute(
            select(func.coalesce(func.max(message_deliveries.c.turn_position), -1)).where(
                message_deliveries.c.turn_id == turn_id
            )
        ).scalar_one()
    ) + 1
    values = {
        "state": "accepted",
        "message_id": delivery_id,
        "turn_id": turn_id,
        "turn_role": "steer",
        "turn_position": position,
        "snapshot_json": None,
        "dispatch_text": None,
        "materialized_at": now,
        "current_attempt_id": None,
        "current_attempt_kind": None,
        "current_target_turn_id": None,
        "current_expected_native_turn_id": None,
        "current_receipt_outcome": None,
        "current_receipt_json": "{}",
        "current_attempt_opened_at": None,
    }
    accepted = cas_delivery(
        conn,
        delivery_id,
        expected_version=int(delivery["version"]),
        expected_states=(str(delivery["state"]),),
        values=values,
        history_event={
            "kind": str(delivery.get("current_attempt_kind") or evidence.get("kind") or "start"),
            "attempt_id": delivery.get("current_attempt_id"),
            **_carry_envelope(delivery, steered=target_turn),
            "turn_id": turn_id,
            "outcome": "accepted",
            "evidence": evidence,
        },
    )
    if accepted is None:
        return None

    _insert_message(conn, message_id=delivery_id, snapshot=snapshot, members=[delivery], turn=target_turn, accepted_at=now)
    conn.execute(
        update(show_session_events)
        .where(show_session_events.c.delivery_id == delivery_id)
        .where(show_session_events.c.message_id.is_(None))
        .values(message_id=shown_id(delivery_id))
    )
    _speech_accepted(conn, target_turn, [accepted])
    _materialize_browser_custody(conn, target_turn, [accepted])
    if target_turn.get("state") == "terminal":
        carry_accepted_inputs(conn, target_turn, [accepted], late=True)
    return accepted


def attempt_deliveries(conn: Connection, attempt_id: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            select(message_deliveries)
            .where(message_deliveries.c.current_attempt_id == attempt_id)
            .order_by(message_deliveries.c.submitted_at, message_deliveries.c.id)
        ).mappings()
    ]


def materialize_steer_acceptance(
    conn: Connection,
    *,
    leader_delivery_id: str,
    expected_attempt_id: str,
    turn_id: str,
    evidence: dict[str, Any],
    handed_at: str | None = None,
) -> list[dict[str, Any]]:
    leader = get_delivery(conn, leader_delivery_id)
    if leader is None or leader.get("current_attempt_id") != expected_attempt_id:
        return []
    rows = attempt_deliveries(conn, expected_attempt_id)
    if not rows or any(
        row["state"] not in {"steering", "reconciling_steer"}
        or row.get("current_target_turn_id") != turn_id
        for row in rows
    ):
        return []
    target_turn = get_turn(conn, turn_id)
    if target_turn is None or any(row["session_id"] != target_turn["session_id"] for row in rows):
        return []
    # When the program had it, or else when the attempt began: the receipt can be recorded later than the answer.
    now = handed_at or leader["current_attempt_opened_at"] or turn_now_iso()
    message_id = str(rows[0]["id"])
    snapshot = _merged_initial_snapshot(rows)
    first_position = int(
        conn.execute(
            select(func.coalesce(func.max(message_deliveries.c.turn_position), -1)).where(
                message_deliveries.c.turn_id == turn_id
            )
        ).scalar_one()
    ) + 1
    successors = _insert_message(conn, message_id=message_id, snapshot=snapshot, members=rows, turn=target_turn, accepted_at=now)
    accepted: list[dict[str, Any]] = []
    for offset, row in enumerate(rows):
        saved = cas_delivery(
            conn,
            str(row["id"]),
            expected_version=int(row["version"]),
            expected_states=(str(row["state"]),),
            values={
                "state": "accepted",
                "message_id": message_id,
                "turn_id": turn_id,
                "turn_role": "steer",
                "turn_position": first_position + offset,
                "snapshot_json": None,
                "dispatch_text": None,
                "materialized_at": now,
                "current_attempt_id": None,
                "current_attempt_kind": None,
                "current_target_turn_id": None,
                "current_expected_native_turn_id": None,
                "current_receipt_outcome": None,
                "current_receipt_json": "{}",
                "current_attempt_opened_at": None,
            },
            history_event={
                "kind": "steer",
                **(turn_speech.take_transition(conn, target_turn) if row['id'] == message_id else {}),
                **_carry_envelope(row, steered=target_turn),
                **_batch_member(conn, row, rows, turn_id=turn_id),
                "attempt_id": expected_attempt_id,
                "turn_id": turn_id,
                "outcome": "accepted",
                "evidence": evidence,
            },
        )
        if saved is None:
            raise RuntimeError("steer Delivery batch materialization CAS lost")
        accepted.append(saved)
        conn.execute(
            update(show_session_events)
            .where(show_session_events.c.delivery_id == str(row["id"]))
            .where(show_session_events.c.message_id.is_(None))
            .values(message_id=shown_id(message_id))
        )
    from storage import seen_messages

    with seen_messages.aside(conn):
        seen_messages.accepted(conn, accepted, message_id)
    _speech_accepted(conn, target_turn, accepted)
    _materialize_browser_custody(conn, target_turn, accepted)
    if target_turn.get("state") == "terminal":
        carry_accepted_inputs(conn, target_turn, accepted, late=True)
        with seen_messages.aside(conn):  # What its end means for a message was asked before this one was known to be in it.
            seen_messages.turn_over(conn, target_turn["session_id"], turn_id)
    if successors:
        accepted[0]['_successors'] = successors
    return accepted


def mark_attempt_receipt(
    conn: Connection,
    delivery_id: str,
    *,
    expected_version: int,
    outcome: Literal["accepted", "unknown"],
    receipt: dict[str, Any],
) -> dict[str, Any] | None:
    if outcome not in {"accepted", "unknown"}:
        raise ValueError(f"unsupported steer receipt outcome: {outcome}")
    delivery = get_delivery(conn, delivery_id)
    if delivery is None:
        return None
    kind = str(delivery.get("current_attempt_kind") or "")
    if kind != "steer":
        return None
    return cas_delivery(
        conn,
        delivery_id,
        expected_version=expected_version,
        expected_states=(
            ("steering", "reconciling_steer")
            if outcome == "accepted" and delivery.get("current_receipt_outcome") == "unknown"
            else ("steering",)
        ),
        values={
            "state": "reconciling_steer",
            "current_receipt_outcome": outcome,
            "current_receipt_json": _canonical_json(receipt),
        },
        history_event={
            "kind": kind or "attempt",
            "attempt_id": delivery.get("current_attempt_id"),
            "turn_id": delivery.get("current_target_turn_id"),
            "outcome": outcome,
            "receipt": receipt,
        },
    )


def mark_attempt_unknown(
    conn: Connection,
    delivery_id: str,
    *,
    expected_version: int,
    receipt: dict[str, Any],
) -> dict[str, Any] | None:
    return mark_attempt_receipt(
        conn,
        delivery_id,
        expected_version=expected_version,
        outcome="unknown",
        receipt=receipt,
    )


def mark_attempt_receipt_batch(
    conn: Connection,
    *,
    leader_delivery_id: str,
    outcome: Literal["accepted", "unknown"],
    receipt: dict[str, Any],
) -> list[dict[str, Any]]:
    leader = get_delivery(conn, leader_delivery_id)
    attempt_id = str((leader or {}).get("current_attempt_id") or "")
    if not attempt_id:
        return []
    rows = attempt_deliveries(conn, attempt_id)
    if not rows or any(
        row["state"] not in {"steering", "reconciling_steer"}
        or (
            row["state"] == "reconciling_steer"
            and row.get("current_receipt_outcome") != outcome
            # Definitive acceptance upgrades an earlier UNKNOWN reconciliation,
            # never the reverse. Both still belong to this exact current attempt.
            and not (outcome == "accepted" and row.get("current_receipt_outcome") == "unknown")
        )
        for row in rows
    ):
        return []
    saved_rows: list[dict[str, Any]] = []
    for row in rows:
        if row["state"] == "reconciling_steer" and row.get("current_receipt_outcome") == outcome:
            saved_rows.append(row)
            continue
        saved = mark_attempt_receipt(
            conn,
            str(row["id"]),
            expected_version=int(row["version"]),
            outcome=outcome,
            receipt=receipt,
        )
        if saved is None:
            raise RuntimeError("steer Delivery batch receipt persistence CAS lost")
        saved_rows.append(saved)
    return saved_rows


def record_definitive_attempt(
    conn: Connection,
    delivery_id: str,
    *,
    expected_version: int,
    expected_states: Iterable[str],
    outcome: str,
    next_state: str,
    next_priority: str | None = None,
    next_turn_id: str | None = None,
    receipt: dict[str, Any] | None = None,
    unsent: bool = False,
) -> dict[str, Any] | None:
    delivery = get_delivery(conn, delivery_id)
    if delivery is None:
        return None
    values: dict[str, Any] = {
        "state": next_state,
        "current_attempt_id": None,
        "current_attempt_kind": None,
        "current_target_turn_id": next_turn_id,
        "current_expected_native_turn_id": None,
        "current_receipt_outcome": None,
        "current_receipt_json": "{}",
        "current_attempt_opened_at": None,
    }
    if next_priority and not for_the_agent_alone(delivery):  # It speaks of the last message, so nothing may come before it.
        values["priority"] = next_priority
    if next_state in {"queued", "reserved", "retired"}:
        values.update(turn_id=None, turn_role=None, turn_position=None)
    if next_state == "retired":
        values["retired_at"] = utc_now_iso()
    history_kind = str(delivery.get("current_attempt_kind") or "")
    if not history_kind:
        if delivery.get("state") == "claimed":
            history_kind = "start"
        elif delivery.get("state") == "pending_steer":
            history_kind = "steer"
        else:
            history_kind = "interrupt_join"
    return cas_delivery(
        conn,
        delivery_id,
        expected_version=expected_version,
        expected_states=expected_states,
        values=values,
        unsent=unsent,
        history_event={
            "kind": history_kind,
            "attempt_id": delivery.get("current_attempt_id"),
            "turn_id": delivery.get("current_target_turn_id"),
            "outcome": outcome,
            "receipt": receipt or {},
        },
    )


def _reserve_quota_at_end(
    conn: Connection, turn: dict[str, Any], settled: dict[str, Any], inputs: list[dict[str, Any]], facts: dict[str, Any],
) -> str | None:
    """The normal terminal CAS already won. Only optional work belongs in the savepoint."""
    try:
        with optional_step(conn):
            from storage import quota_continuations as quota

            cut = quota.ending(conn, turn, facts, settled["terminal_at"])
            if not cut:
                return None
            owner = quota.reserve(conn, settled, inputs, cut)
            if owner:
                cut["quota_delivery_id"] = owner
            evidence = _json_object(settled["terminal_evidence_json"])
            saved = _canonical_json({**evidence, "ending": cut})
            conn.execute(update(session_turns).where(session_turns.c.id == turn["id"]).values(terminal_evidence_json=saved))
    except StepFailed:
        logging.getLogger(__name__).warning("Quota continuation reservation failed for Turn=%s", turn["id"])
        return None
    settled["terminal_evidence_json"] = saved
    return owner


def person_stop_origin(turn: dict[str, Any]) -> dict[str, str]:
    """Only the originating control can attribute an interruption, never a joining cancel."""
    if turn.get("control_mode") == "stop_only" and _json_object(turn.get("control_receipt_json")).get("origin") == "person_stop":
        return {"origin": "person_stop"}
    return {}


def quiet_end(turn: dict, evidence: dict) -> None:
    facts = _json_object(turn['terminal_evidence_json'])
    if facts.get('speaks_by_send') is True:
        # And what its slip was, which the next input is told of (``core.closing_slip``).
        evidence.update({key: facts[key] for key in ('slip', 'closing') if key in facts}, speaks_by_send=True, result_text='')
    if facts.get('partner_private') is True:
        evidence['partner_private'] = True


def terminalize_turn(
    conn: Connection,
    turn_id: str,
    *,
    outcome: str,
    settled_by: str | None,
    evidence_kind: str,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    turn = get_turn(conn, turn_id)
    if turn is None or turn["state"] == "terminal":
        return {"changed": False, "turn": turn}
    from storage.session_delegations import RECEIPT_ELIGIBLE_EVIDENCE_KEY

    # Every end this version writes says so; ends from older versions are history.
    evidence = {**(evidence or {}), RECEIPT_ELIGIBLE_EVIDENCE_KEY: True}
    quiet_end(turn, evidence)
    facts = evidence.pop("quota_cut", None)
    terminal_at = turn_now_iso()
    stopped = (
        outcome == "canceled" and turn["start_receipt_outcome"] == "accepted"
        and (settled_by == "stopped" or (
            settled_by == "adapter_not_active" and evidence_kind == "stop_not_active"
            and turn["control_receipt_outcome"] == "not_active"
        ))
        and (
            (turn["control_state"] in ("interrupting", "waiting_terminal", "reconciling") and person_stop_origin(turn))
            # With no runtime there is no interrupt receipt. A direct Stop may
            # settle the owner, but it cannot claim an existing control's origin.
            or (evidence_kind == "runtime_gone" and evidence.get("origin") == "person_stop"
                and turn["control_mode"] is None)
        )
    )
    if stopped:
        evidence["ending"] = {"cause": "person_stop", "at": terminal_at, "turn_id": turn_id}
    broke_off = outcome == "failed" and turn["start_receipt_outcome"] == "accepted"
    if broke_off and not facts:
        from storage.person_stop import cut_cause

        if cause := cut_cause(evidence):
            evidence["cut"] = {"cause": cause, "at": terminal_at, "turn_id": turn_id}
    values = {
        "state": "terminal",
        "terminal_outcome": outcome,
        "settled_by": settled_by,
        "terminal_evidence_kind": evidence_kind,
        "terminal_evidence_json": _canonical_json(evidence or {}),
        "terminal_at": terminal_at,
    }
    if outcome == "not_written" and turn.get("start_attempt_id"):
        if turn.get("start_receipt_outcome") == "accepted":
            return {"changed": False, "turn": turn}
        values.update(
            {
                "start_receipt_outcome": "not_written",
                "start_receipt_json": _canonical_json(
                    {"kind": evidence_kind, **(evidence or {})}
                ),
            }
        )
    settled = cas_turn(
        conn,
        turn_id,
        expected_version=int(turn["version"]),
        expected_states=(str(turn["state"]),),
        values=values,
    )
    carried: dict[str, Any] = {}
    browser_parked: list[str] = []
    quota_owner = None
    if settled is not None:
        # The checkpoint is recovery evidence for an open Turn, never a second
        # owner. Removing it in this writer transaction prevents a late startup
        # pass from reviving evidence for a terminal Turn.
        from storage.turn_resume_checkpoints import delete_in_connection

        delete_in_connection(conn, turn_id)
        accepted_inputs = deliveries_for_turn(conn, turn_id)
        if stopped or broke_off and (turn["backend"] == "vibey" or "cut" in evidence):
            try:
                with optional_step(conn):
                    from storage.person_stop import record

                    record(conn, settled)
            except StepFailed:
                # The authoritative ending and ordinary carry must survive a
                # failure of the optional model projection.
                logging.getLogger(__name__).warning("%s projection failed for Turn=%s", "Stop" if stopped else "Ending", turn_id)
        if stopped:
            try:
                with optional_step(conn):
                    from storage.person_stop import mark

                    mark(conn, settled)
            except StepFailed:
                logging.getLogger(__name__).warning("Stop mark failed for Turn=%s", turn_id)
        if outcome == "failed" and facts:
            quota_owner = _reserve_quota_at_end(conn, turn, settled, accepted_inputs, facts)
        from storage.browser_handover_receipts import has_grant_storage

        if has_grant_storage(conn):
            from core.restart_resume import stop_requested
            from storage.browser_handover_grants import settle_turn

            # The same writer repairs custody before applying the exact Turn's
            # termination, even when the browser transport has paused.
            _materialize_browser_custody(conn, turn, accepted_inputs)
            cancelled = outcome == "canceled" or stop_requested(conn, turn)
            restart_cut = (evidence_kind == "restart_runtime_missing" and outcome == "failed"
                           and turn["state"] == "active" and turn["start_receipt_outcome"] == "accepted"
                           and not cancelled)
            browser_parked = settle_turn(
                conn, turn, terminal_at=settled["terminal_at"], now=int(time.time()),
                restart_cut=restart_cut, cancelled=cancelled,
            )
        carried = carry_accepted_inputs(conn, settled, accepted_inputs, quota_owned=bool(quota_owner))
        if (quota_owner or outcome == "completed" or "quota_notice" in (turn.get("terminal_evidence_json") or "")
                or (turn.get("initial_delivery_id") or "").startswith("~quota_")):
            from storage import quota_episode

            effect = quota_episode.finish(conn, turn, settled, accepted_inputs, quota_owner)
            if effect:
                carried["quota_effect"] = effect
        if quota_owner:
            carried["quota_owner"] = quota_owner
        from core import closing_slip

        if outcome == "completed" and (closing_slip.LAST_WORDS in evidence or evidence.get(closing_slip.IN_VAIN)):
            try:
                with optional_step(conn):
                    closing_slip.ask_again(conn, settled, evidence.get(closing_slip.LAST_WORDS), in_vain=evidence.get(closing_slip.IN_VAIN))
            except StepFailed:
                logging.getLogger(__name__).warning("Could not bring back the last words of Turn=%s", turn_id, exc_info=True)
    return {"changed": settled is not None, "turn": settled or turn, "browser_parked": browser_parked, **carried}


#: A provider failure that can pass by itself (``ProviderError.kind``). A rate limit, an
#: authentication or quota error, a context that cannot fit, and a failure nothing
#: classified are not: the same request would fail the same way.
TRANSIENT_FAILURE_KINDS = frozenset({"server", "network", "overloaded", "stalled"})
TURN_CARRY_HISTORY_KIND = "turn_carry"
TURN_CARRY_METADATA_KEY = "turn_carry"
_CARRY_ENVELOPE_KEY = "carry_envelope"
#: What opens a carried input, for the Agent and for a person reading the Session.
TURN_CARRY_LINES = {
    "stopped": (
        "The user stopped the previous Turn. The messages below arrived during it. "
        "Do not resume the stopped work unless one of them asks for it."
    ),
    "refreshed": "An earlier Turn was cut short when its Agent restarted. The messages below may already have been handled.",
    # An Agent canceled its Run, or nothing recorded who stopped it.
    "stopped_unattributed": (
        "The previous Turn was stopped. The messages below arrived during it. "
        "Do not resume the stopped work unless one of them asks for it."
    ),
    "failed": "An earlier Turn ended with an error. The messages below may already have been handled.",
    "failed_user": "An earlier Turn ended with an error. The user's last message and the messages below may already have been handled.",
    "continue": "An earlier Turn ended with a failure. Its messages and work so far stand above; go on with whatever is still open.",
}
# A Stop can find that the adapter has already lost the Turn.
_STOP_SETTLEMENTS = frozenset({"stopped", "agent_run_canceled", "adapter_not_active"})
#: ``Connection.info`` key: notices a late acceptance owes, by Turn, for the Turn owner.
LATE_CARRY_NOTICES_KEY = "avibe.late_turn_carry_notices"
#: ``Connection.info`` key: a late acceptance queued a carried input.
LATE_CARRY_CREATED_KEY = "avibe.late_turn_carry_created"
#: To a sender whose input waits behind a failing model (approved copy, model input).
TURN_CARRY_PARKED_NOTICE = (
    "Not handled yet: the target Session's model is failing. Your input stays queued there "
    "and will be delivered with its next Turn; do not resend."
)
#: To a sender whose carried input failed again (approved copy, model input).
TURN_CARRY_EXHAUSTED_NOTICE = (
    "Your message was carried forward once and the next Turn failed too. It will not be "
    "retried automatically; send it again if it still matters: {inputs}"
)
TURN_CARRY_EXHAUSTED_NOTICE_PLURAL = (
    "Your messages were carried forward once and the next Turn failed too. They will not be "
    "retried automatically; send them again if they still matter: {inputs}"
)
TURN_CARRY_EXHAUSTED_NOTICE_NO_SNIPPET = (
    "Your message was carried forward once and the next Turn failed too. It will not be "
    "retried automatically; send it again if it still matters."
)


def _batch_member(
    conn: Connection, row: dict[str, Any], rows: list[dict[str, Any]], *, turn_id: str | None = None,
) -> dict[str, Any]:
    if len(rows) > 1 and not continues_context(row):
        payload = delivery_payload(row)
        if payload['source'] == 'harness':
            from storage import turn_speech
            from storage.carry_members import member_record

            marked = bool(turn_id and turn_speech.marked(conn, turn_id))
            return {'carry_member': member_record(payload, speaks_by_send=marked)}
    return {}


def _own_words(snapshot: Mapping[str, Any]) -> bool:
    """A person's message, mark, or press of a page's button, not another Session's or a Task's input."""
    return snapshot.get("author") == "user" or snapshot.get("author_name") == "show_intent"


def _carry_envelope(delivery: dict[str, Any], *, steered: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """What an accepted input keeps until its Turn ends, to be sent again.

    Acceptance merges an input into one Message and drops its own snapshot. A person's
    own words keep theirs only when they joined a Turn (``steered``) that can say what it
    had read: a Stop or failure before that point puts them back in the queue.
    A Turn's own opening words are never replayed by this path.
    """
    snapshot = _json_object(delivery.get("snapshot_json"))
    # A transcript resume carries no input of its own.
    if (
        (not steered or steered["backend"] != "vibey" if _own_words(snapshot)
         else snapshot.get("source") != "harness" or snapshot.get("type") != "harness")
        or is_quota_row(delivery)
        or (snapshot.get("author_name") == RETRY_HARNESS_SOURCE and failure_retry_binding(delivery))
        or _owner_topic(delivery)
    ):
        return {}
    return {_CARRY_ENVELOPE_KEY: [delivery["snapshot_json"], delivery.get("dispatch_text") or ""]}


def turn_carry(delivery: dict[str, Any]) -> dict[str, Any] | None:
    """The carry that produced this Delivery, if a Turn's end sent it again."""
    for event in _history(delivery.get("delivery_history_json"))["events"]:
        if isinstance(event, dict) and event.get("kind") == TURN_CARRY_HISTORY_KIND:
            return event
    return None


def turn_carry_line(rows: Iterable[Mapping[str, Any]]) -> str | None:
    """The line a batch of carried inputs is read with, as a Harness hint line.

    A batch never mixes carried and fresh inputs (``message_merge_identity``), so
    its first row decides. The inputs' own text is never touched.
    """
    for row in rows:
        metadata = row.get("metadata")
        if not isinstance(metadata, Mapping):
            snapshot = _json_object(row.get("snapshot_json")) if row.get("snapshot_json") else row
            metadata = _json_object(snapshot.get("metadata_json"))
        return TURN_CARRY_LINES.get(str(metadata.get(TURN_CARRY_METADATA_KEY) or ""))
    return None


def _carry_reason(turn: dict[str, Any]) -> str | None:
    if turn.get("settled_by") in _STOP_SETTLEMENTS:
        ending = _json_object(turn.get("terminal_evidence_json")).get("ending")
        by_person = {"cause": "person_stop", "at": turn.get("terminal_at"), "turn_id": turn["id"]}
        return "stopped" if ending == by_person else "stopped_unattributed"
    if turn.get("settled_by") == "backend_refresh":
        return "refreshed"
    # Any failure that ended a Turn with accepted inputs, whatever recorded it: a
    # terminal result, a restart that found no runtime, a native terminal (#4010 review).
    if turn.get("terminal_outcome") == "failed":
        return "failed"
    return None


OUTAGE_TRIAL_KIND = "outage_trial"


def outage_trial_claim(delivery: dict[str, Any], turn_id: str) -> dict[str, Any] | None:
    return next((event for event in _history(delivery.get("delivery_history_json"))["events"]
                 if isinstance(event, dict) and event.get("kind") == OUTAGE_TRIAL_KIND and event.get("turn_id") == turn_id), None)


def is_outage_trial(delivery: dict[str, Any], turn_id: str) -> bool:
    """Only a claim for this exact Turn opts out of ordinary start replay."""
    return outage_trial_claim(delivery, turn_id) is not None


TURN_CARRY_RELEASE_KIND = "turn_carry_release"


def current_parked_carry(delivery: dict[str, Any]) -> dict[str, Any] | None:
    """A notice may be released and parked again on a different route."""
    for event in reversed(_history(delivery.get("delivery_history_json"))["events"]):
        if not isinstance(event, dict):
            continue
        if event.get("kind") == TURN_CARRY_RELEASE_KIND:
            return None
        if event.get("kind") == TURN_CARRY_HISTORY_KIND:
            if event.get("model_arrived") and requires_explicit_start_retry(delivery):
                return None  # It went for that model, and its start was refused since. That hold owns it now.
            return event if event.get("wait_for_input") else None
    return None


def waiting_for_external_input(delivery: dict[str, Any]) -> bool:
    return current_parked_carry(delivery) is not None


#: ``agent_runs.source_actor`` suffix of the notices a carry sends its senders.
TURN_CARRY_NOTICE_ACTOR_MARKER = ":turn-carry-"
AGENT_RUN_FAILURE_NOTICE_ACTOR_MARKER = ":notice:"


OUTAGE_ACTION_ACTOR_SUFFIX = f"{TURN_CARRY_NOTICE_ACTOR_MARKER}outage"


def is_outage_action_run(source_kind: Any, source_actor: Any) -> bool:
    return source_kind == "callback" and str(source_actor or "").endswith(OUTAGE_ACTION_ACTOR_SUFFIX)


def is_failure_notice_run(source_kind: Any, source_actor: Any) -> bool:
    if source_kind == "harness_failure_report" and source_actor == "delivery_action":
        return True
    if source_kind != "callback":
        return False
    actor = str(source_actor or "")
    if actor.startswith(("quota-waiting:", "quota-stopped:")):
        return True
    return actor.endswith((
        f"{TURN_CARRY_NOTICE_ACTOR_MARKER}parked", f"{TURN_CARRY_NOTICE_ACTOR_MARKER}exhausted",
        OUTAGE_ACTION_ACTOR_SUFFIX,
        f"{AGENT_RUN_FAILURE_NOTICE_ACTOR_MARKER}failed", f"{AGENT_RUN_FAILURE_NOTICE_ACTOR_MARKER}canceled",
    ))


def outage_route(conn: Connection, delivery: dict[str, Any]) -> tuple[str, str] | None:
    """Exact outage carries only; PR 1's ordinary parked rows do not qualify."""
    carry = current_parked_carry(delivery)
    if carry and carry.get("quota_leader"):
        return None  # Only its leader participates in either outage scan.
    if not carry or any(
        isinstance(event, dict) and event.get("kind") == "outage_binding_changed"
        for event in _history(delivery.get("delivery_history_json"))["events"]
    ):
        return None
    route = carry.get("outage_route")
    if isinstance(route, list) and len(route) == 2 and all(isinstance(value, str) and value for value in route):
        return route[0], route[1]
    # PR 1 stored only the verdict. Use the Session's pinned selection as the
    # upgrade fallback, not an unrelated model or a generic parked carry.
    turn = get_turn(conn, str(carry.get("source_turn_id") or ""))
    provenance = _json_object(_json_object((turn or {}).get("terminal_evidence_json")).get("output_provenance"))
    if turn is None or provenance.get("unprocessed_model_route_failure") is not True:
        return None
    binding = conn.execute(select(agent_sessions.c.agent_backend, agent_sessions.c.model).where(
        agent_sessions.c.id == delivery.get("session_id"),
    )).one_or_none()
    if binding is None or not binding.model or binding.agent_backend != turn["backend"]:
        return None
    return binding.agent_backend, binding.model


def outage_trial_slots(conn: Connection, route: tuple[str, str], *, verified: bool) -> bool:
    """One route slot, held by an exact Turn rather than a timer or process."""
    owner = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _outage_slot_key(route)))
    turn = get_turn(conn, str(_json_object(owner).get("turn_id") or ""))
    return bool(turn and (turn["state"] == "starting" or (not verified and turn["state"] == "active")))


def outage_episode_has_live_trial(conn: Connection, episode: str) -> bool:
    """Verified release can have more than one active owner; the route slot isn't an inventory."""
    # A short-circuited result can pin a WAL snapshot even after pool check-in.
    with conn.execute(select(session_turns.c.id, message_deliveries.c.delivery_history_json).join(
        message_deliveries, message_deliveries.c.id == session_turns.c.initial_delivery_id,
    ).where(
        text(f"session_turns.{_LIVE_TURN_INDEX_PREDICATE}"),
        message_deliveries.c.delivery_history_json.contains(episode),
    )) as result:
        return any((outage_trial_claim(dict(row), row["id"]) or {}).get("episode") == episode for row in result.mappings())


def outage_route_state(conn: Connection, route: tuple[str, str]) -> dict[str, Any]:
    return _json_object(conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _outage_success_key(route))))


def is_outage_action_delivery(delivery: dict[str, Any]) -> bool:
    return any(
        isinstance(event, dict) and event.get("kind") == "outage_action_notice"
        for event in _history(delivery.get("delivery_history_json"))["events"]
    )


def no_automatic_unknown_start_replay(delivery: dict[str, Any], turn_id: str) -> bool:
    return is_outage_trial(delivery, turn_id) or is_outage_action_delivery(delivery)


def release_to_a_model(conn: Connection, delivery: dict[str, Any], route: tuple[str, str] | None) -> None:
    """Its chat has a model now. Behind the Model Hub it joins what is held for that route; else it is an ordinary input."""
    if route is not None:
        park_outage_action_delivery(conn, delivery["id"], route, state="queued", model_arrived=True)
    elif cas_delivery(
        conn, delivery["id"], expected_version=int(delivery["version"]), expected_states=("queued",),
        values={}, history_event={"kind": "queue", "reason": "model_arrived", "model_arrived": True},
    ) is None:
        raise RuntimeError("Waiting input lost its place")


def park_outage_action_delivery(
    conn: Connection, delivery_id: str, route: tuple[str, str], *, state: str = "reserved", model_arrived: bool = False,
) -> None:
    """Transfer a new caller notice, or words whose model has arrived, to the very same held-input lane."""
    row = get_delivery(conn, delivery_id)
    episode = mark_outage_route_waiting(conn, route)
    updated = cas_delivery(
        conn, delivery_id, expected_version=int(row["version"]), expected_states=(state,),
        values={"state": "queued"} if state == "reserved" else {}, history_event={
            "kind": TURN_CARRY_HISTORY_KIND, "source_turn_id": None,
            "original_id": delivery_id, "wait_for_input": True, "outage_route": list(route), "outage_episode": episode,
            **({"quota_wait": True} if row.get("dedupe_key") == f"quota:{row['session_id']}" else {}),
            **({"model_arrived": True} if model_arrived else {}),
        },
    )
    if updated is None:
        raise RuntimeError("Outage notice lost its Delivery reservation")


def _outage_slot_key(route: tuple[str, str]) -> str:
    return "harness_outage_turn:" + _canonical_json(route)


def record_outage_trial_slot(conn: Connection, route: tuple[str, str], turn_id: str) -> None:
    values = {"value_json": _canonical_json({"turn_id": turn_id}), "updated_at": turn_now_iso()}
    statement = sqlite_insert(state_meta).values(key=_outage_slot_key(route), **values)
    conn.execute(statement.on_conflict_do_update(index_elements=[state_meta.c.key], set_=values))


def _outage_hold_query(route: tuple[str, str]) -> Select:
    return select(message_deliveries).join(
        agent_sessions, agent_sessions.c.id == message_deliveries.c.session_id,
    ).where(
        agent_sessions.c.status == "active",
        agent_sessions.c.agent_backend == route[0],
        message_deliveries.c.state == "queued",
        message_deliveries.c.delivery_history_json.like('%"wait_for_input":true%'),
    )


def outage_holds(conn: Connection, route: tuple[str, str]) -> list[dict[str, Any]]:
    """Live FIFO candidates; Session and route eligibility belong to the runtime owner."""
    from storage.messages_service import canonical_message_timestamp
    from storage.quota_continuations import cuts, pressed

    def route_order(row):
        # Keep a wait's Session position across re-cuts, but let other
        # Sessions try the route before that same request gets another turn.
        # Where somebody pressed Retry, his chat is the next.
        history = cuts(row) if is_quota_row(row) else []
        if history and pressed(row):
            return "", row["id"]
        cut_at = history[-1].get("at") if history else None
        return canonical_message_timestamp(cut_at or row["submitted_at"]) or "", row["id"]

    rows = conn.execute(_outage_hold_query(route)).mappings()
    holds = [dict(row) for row in rows if outage_route(conn, dict(row)) == route]
    return sorted(holds, key=route_order)


def queued_head_id(session_id: str | ColumnElement[str]) -> ColumnElement[str]:
    """Observe the same head in the idle scan and the cross-Session outage gate.

    Both probes use Session/state FIFO order, without sorting live work.
    """
    c = message_deliveries.c
    head = (
        select(c.id).where(c.session_id == session_id, c.state == "queued")
        .order_by(c.submitted_at, c.id).limit(1).correlate_except(message_deliveries)
    )
    return func.coalesce(head.where(c.priority == "p1").scalar_subquery(), head.scalar_subquery())


def outage_episode_busy(
    conn: Connection, episode: str, route: tuple[str, str] | None, *, for_summary: bool = False,
) -> bool:
    if outage_episode_has_live_trial(conn, episode):
        return True
    if route is None:
        return False
    # No FIFO sort or payloads under the terminal writer. Only the summary
    # may disregard a retained sibling that cannot advance without new input.
    c = message_deliveries.c
    query = _outage_hold_query(route).with_only_columns(c.id, c.session_id, c.delivery_history_json)
    with conn.execute(query) as result:
        for mapping in result.mappings():
            row = dict(mapping)
            carry = current_parked_carry(row) or {}
            # Keep the summary's original episode match. For success, also
            # count a legacy carry whose route was inferred without an episode.
            owner = carry.get("outage_episode", episode)
            if not for_summary and owner is None:
                owner = episode
            if owner != episode or outage_route(conn, row) != route:
                continue
            if not for_summary or not outage_hold_needs_external_input(conn, row):
                return True
    return False


def _session_outage_queue_head(conn: Connection, session_id: str) -> dict[str, Any] | None:
    row = conn.execute(select(
        message_deliveries.c.id, message_deliveries.c.session_id, message_deliveries.c.delivery_history_json,
    ).where(message_deliveries.c.id == queued_head_id(session_id))).mappings().first()
    return dict(row) if row is not None else None


def is_session_outage_head(conn: Connection, delivery: dict[str, Any]) -> bool:
    """The delivery scan observes exactly one queued head per idle Session."""
    head = _session_outage_queue_head(conn, delivery["session_id"])
    return head is not None and head["id"] == delivery["id"]


def outage_hold_needs_external_input(conn: Connection, delivery: dict[str, Any]) -> bool:
    """An input that cannot advance by outage recovery alone does not pin its episode."""
    if requires_explicit_start_retry(delivery):
        return True
    head = _session_outage_queue_head(conn, delivery["session_id"])
    return bool(head and head["id"] != delivery["id"] and (
        requires_explicit_start_retry(head)
        or (waiting_for_external_input(head) and outage_route(conn, head) is None)
    ))


_OUTAGE_SUCCESS = "harness_outage_success:"


def _outage_success_key(route: tuple[str, str]) -> str:
    return _OUTAGE_SUCCESS + _canonical_json(route)


def spaced_outage_routes(conn: Connection) -> dict[tuple[str, str], str | None]:
    """The routes whose next try waits for its distance, each with the generation of its last cut."""
    rows = conn.execute(select(state_meta.c.key, state_meta.c.value_json).where(
        state_meta.c.key >= _OUTAGE_SUCCESS, state_meta.c.key < _OUTAGE_SUCCESS[:-1] + ";"))
    states = [(json.loads(row.key.removeprefix(_OUTAGE_SUCCESS)), _json_object(row.value_json)) for row in rows]
    return {(backend, model): state.get("generation") for (backend, model), state in states
            if "quota_pace" in state and not state.get("verified")}


def outage_hold_generation(conn: Connection, route: tuple[str, str]) -> str | None:
    value = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _outage_success_key(route)))
    generation = _json_object(value).get("generation")
    return str(generation) if generation else None


_OUTAGE_SUCCESS_ROW = select(state_meta.c.value_json, state_meta.c.updated_at).where(state_meta.c.key == bindparam("route_key"))


def _pending_outage_success(
    conn: Connection, key: str, observed_at: str | None,
) -> tuple[str, dict[str, Any]] | None:
    pending = conn.execute(_OUTAGE_SUCCESS_ROW, {"route_key": key}).one_or_none()
    if pending is None:
        return None
    info = _json_object(pending.value_json)
    # Closing the action summary does not release siblings behind an explicit retry.
    if info.get("verified"):
        return None
    if observed_at is not None and _utc_instant(pending.updated_at) > _utc_instant(observed_at):
        return None
    return pending.value_json, info


def has_waiting_outage_route(conn: Connection, route: tuple[str, str], observed_at: str | None = None) -> bool:
    return _pending_outage_success(conn, _outage_success_key(route), observed_at) is not None


def record_outage_route_success(conn: Connection, route: tuple[str, str], observed_at: str) -> bool:
    """Only while there is held work: persist the Hub's exact observation across restart."""
    key = _outage_success_key(route)
    pending = _pending_outage_success(conn, key, observed_at)
    if pending is None:
        return False
    value_json, info = pending
    info.pop("quota_pace", None)
    written = conn.execute(update(state_meta).where(
        state_meta.c.key == key, state_meta.c.value_json == value_json,
    ).values(value_json=_canonical_json({**info, "verified": True}), updated_at=observed_at))
    return bool(written.rowcount)


def mark_outage_route_waiting(conn: Connection, route: tuple[str, str]) -> str:
    # Equality is generation-based, not wall-clock time. A late steer can add
    # an older original input while a read-only FIFO scan is in progress.
    prior = outage_route_state(conn, route)
    episode = str((prior.get("episode") if not prior.get("closed") else None) or uuid.uuid4().hex)
    retained = prior.get("retained") if prior.get("episode") == episode else None
    state = {"generation": uuid.uuid4().hex, "episode": episode, "retained": retained or {}}
    if "quota_pace" in prior and not prior.get("verified"):
        state["quota_pace"] = prior["quota_pace"]
    values = {"value_json": _canonical_json(state), "updated_at": turn_now_iso()}
    statement = sqlite_insert(state_meta).values(key=_outage_success_key(route), **values)
    conn.execute(statement.on_conflict_do_update(index_elements=[state_meta.c.key], set_=values))
    return episode


_QUOTA_MINUTES = (5, 10, 20, 30)
AWAY_MINUTES = (1, 2, *_QUOTA_MINUTES)  # Most outages are short.


def _quota_distance(state: dict[str, Any], now: datetime) -> tuple[int, float]:
    pace = state.get("quota_pace")
    if state.get("verified") or not isinstance(pace, dict):
        return 0, 0.0
    try:
        minutes = pace["minutes"]
        remaining = (_utc_instant(pace["next"]) - now).total_seconds()
        if type(minutes) is int and minutes in AWAY_MINUTES and remaining <= 1800:
            return minutes, remaining
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        pass
    return 0, 0.0


def quota_trial_deferred(conn: Connection, route: tuple[str, str]) -> bool:
    """Optional extra gate on a quota trial only. Never change Hub/source admission."""
    from storage.message_revisions import rollback_guard

    lost_write = rollback_guard(conn)
    try:
        return _quota_distance(outage_route_state(conn, route), _utc_instant(turn_now_iso()))[1] > 0
    except Exception:
        if lost_write():
            raise
        logging.getLogger(__name__).warning("Quota trial distance unavailable")
        return False


def record_quota_distance(conn: Connection, route: tuple[str, str], cut: dict[str, Any], *, trial: bool,
                          person: bool) -> None:
    """One streak per backend/model. Joining a queue is not a provider attempt."""
    try:
        with optional_step(conn):
            state = outage_route_state(conn, route)
            now = _utc_instant(cut["at"])
            prior, _ = _quota_distance(state, now)
            if cut.get("reset_at") and not cut.get("paced"):
                state.pop("quota_pace", None)
            elif trial or person or not prior:
                steps = AWAY_MINUTES if cut.get("away") else _QUOTA_MINUTES
                further = trial and prior and not person
                minutes = next((step for step in steps if step > prior), steps[-1]) if further else steps[0]
                state["quota_pace"] = {"minutes": minutes, "next": (now + timedelta(minutes=minutes)).isoformat()}
            else:
                return
            conn.execute(update(state_meta).where(state_meta.c.key == _outage_success_key(route)).values(
                value_json=_canonical_json(state)))
    except StepFailed:
        logging.getLogger(__name__).warning("Quota trial distance not recorded for Turn=%s", cut["turn_id"])


def forget_quota_distance(conn: Connection, route: tuple[str, str], *, others_got_through: bool = False) -> None:
    state = outage_route_state(conn, route)
    if state.pop("quota_pace", None) is not None:
        if others_got_through:  # Until the next cut: one that still fails then is counted as failing alone.
            state["others_got_through"] = True
        conn.execute(update(state_meta).where(state_meta.c.key == _outage_success_key(route)).values(
            value_json=_canonical_json(state)))


def record_outage_retained_runs(conn: Connection, route: tuple[str, str], episode: str, by_caller: dict[str, list[str]]) -> None:
    """No outbox item until action is needed; only the route owner tracks retained work."""
    current = outage_route_state(conn, route)
    if current.get("closed") or current.get("episode") != episode:
        return
    retained = current.get("retained") or {}
    for caller, run_ids in by_caller.items():
        retained[caller] = sorted(set(retained.get(caller, ())) | set(run_ids))
    conn.execute(update(state_meta).where(state_meta.c.key == _outage_success_key(route)).values(
        value_json=_canonical_json({**current, "retained": retained}),
    ))


def close_outage_episode(conn: Connection, route: tuple[str, str], episode: str) -> None:
    current = outage_route_state(conn, route)
    if current.get("episode") == episode and not current.get("closed"):
        conn.execute(update(state_meta).where(state_meta.c.key == _outage_success_key(route)).values(
            value_json=_canonical_json({**current, "closed": True}),
        ))


def has_verified_outage_recovery(conn: Connection, delivery: dict[str, Any], route: tuple[str, str]) -> bool:
    row = conn.execute(_OUTAGE_SUCCESS_ROW, {"route_key": _outage_success_key(route)}).one_or_none()
    if not row or _json_object(row.value_json).get("verified") is not True:
        return False
    carry = turn_carry(delivery) or {}
    source = get_turn(conn, str(carry.get("source_turn_id") or ""))
    terminal_at = (source or {}).get("terminal_at") or delivery.get("submitted_at")
    return bool(terminal_at and _utc_instant(terminal_at) <= _utc_instant(row.updated_at))


def run_waits_for_outage_recovery(conn: Connection, run_id: str) -> bool:
    """Read the recorded recovery wait for one already-authorized Run, without probing the Hub."""
    run, delivery, session = agent_runs.c, message_deliveries.c, agent_sessions.c
    row = _one(conn, select(
        delivery.id, delivery.session_id, delivery.submitted_at, delivery.delivery_history_json, session.agent_backend,
    ).select_from(agent_runs.join(message_deliveries, delivery.id == run.delivery_id).join(
        agent_sessions, session.id == delivery.session_id,
    )).where(
        run.id == run_id, run.status.in_(("queued", "pending", "running", "processing")),
        run.cancel_requested == 0, delivery.state == "queued", session.status == "active",
    ))
    if row is None:
        return False
    route = outage_route(conn, row)
    return (
        route is not None
        and route[0] == row["agent_backend"]
        and not outage_hold_needs_external_input(conn, row)
        and not has_verified_outage_recovery(conn, row, route)
    )


def _utc_instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _is_new_work(conn: Connection, delivery: Mapping[str, Any]) -> bool:
    """Whether starting this input releases parked ones: a person's Retry, or an
    input no Turn carried that is not itself a carry notice. Two Sessions with
    failing models must not wake each other through their notices (#4010 review).
    """
    if (retry := failure_retry_binding(dict(delivery))) and not retry.get("carry_wake"):
        return True
    if turn_carry(dict(delivery)) is not None:
        return False
    actors = conn.execute(
        select(agent_runs.c.source_kind, agent_runs.c.source_actor).where(
            agent_runs.c.delivery_id == str(delivery["id"]),
        )
    ).all()
    return not any(is_failure_notice_run(kind, actor) for kind, actor in actors)


def release_parked_inputs(conn: Connection, session_id: str, *, turn_id: str) -> None:
    """Fresh work started a Turn: parked inputs go with the Session's next Turns.

    Called from every claim that starts a Turn, however its input arrived (queued,
    sent straight into an idle Session, a Retry, a replacement). A Turn of carried
    inputs alone releases nothing, so a parked input never wakes itself.
    """
    # Only rows that ever parked: the marker is in the canonical history text.
    for row in conn.execute(select(
        message_deliveries.c.id, message_deliveries.c.version, message_deliveries.c.delivery_history_json,
        message_deliveries.c.session_id,
    ).where(
        message_deliveries.c.session_id == session_id, message_deliveries.c.state == "queued",
        message_deliveries.c.delivery_history_json.like('%"wait_for_input":true%'),
    ).order_by(message_deliveries.c.submitted_at, message_deliveries.c.id)).mappings().all():
        row = dict(row)
        carry = current_parked_carry(row)
        if carry and not carry.get("quota_wait") and outage_route(conn, row) is None:
            cas_delivery(
                conn, str(row["id"]), expected_version=int(row["version"]), expected_states=("queued",),
                values={}, history_event={"kind": TURN_CARRY_RELEASE_KIND, "turn_id": turn_id},
            )


def can_start_carried_batch(conn: Connection, session_id: str, rows: list[dict[str, Any]]) -> bool:
    """A parked input does not itself wake its Session, even after a restart."""
    return not any(waiting_for_external_input(row) for row in rows)


def _carriable_run_ids(conn: Connection, delivery: dict[str, Any]) -> list[str] | None:
    """The live Runs of an input, or ``None`` when one of them was called off."""
    rows = list(conn.execute(
        select(agent_runs.c.id, agent_runs.c.status, agent_runs.c.cancel_requested)
        .where(agent_runs.c.delivery_id == str(delivery["id"]))
        .order_by(agent_runs.c.created_at, agent_runs.c.id)
    ).mappings())
    if any(row["cancel_requested"] for row in rows):
        return None
    return [str(row["id"]) for row in rows if row["status"] in {"queued", "pending", "running", "processing"}]


def _rebind_runs(
    conn: Connection, run_ids: list[str], delivery_id: str, *, source_turn_id: str, quota_wait: dict[str, Any] | None = None,
) -> None:
    for run_id in run_ids:
        metadata = _json_object(conn.execute(
            select(agent_runs.c.metadata_json).where(agent_runs.c.id == run_id)
        ).scalar_one_or_none())
        metadata[TURN_CARRY_METADATA_KEY] = {"source_turn_id": source_turn_id}
        if quota_wait is not None:
            metadata["quota_wait"] = quota_wait
        conn.execute(update(agent_runs).where(agent_runs.c.id == run_id).values(
            delivery_id=delivery_id, metadata_json=_canonical_json(metadata),
        ))


DIRECT_EMPTY_REPLY_KEY = "direct_empty_reply"
#: ``output_provenance`` of a stopped Vibey Turn: the last row in the last request the model began to answer.
READ_THROUGH_KEY = "read_through"


def _vibey_empty_reply_consumed_input(
    conn: Connection, turn: Mapping[str, Any], delivery: Mapping[str, Any], provenance: Mapping[str, Any],
) -> bool:
    """A transcript Retry already includes this input; do not queue a second copy."""
    return bool(
        turn.get("backend") == "vibey"
        and provenance.get(DIRECT_EMPTY_REPLY_KEY) is True
        and delivery.get("message_id")
        and conn.execute(
            select(messages.c.id).where(messages.c.id == delivery["message_id"], messages.c.context_seq.is_not(None))
        ).first()
    )


def continues_context(row: Mapping[str, Any]) -> bool:
    if row.get('state') not in ('claimed', 'accepted') or not str(row.get('id')).endswith('~carry'):
        return False
    return any(
        event.get('turn_id') == row['turn_id'] and event.get('continue_context')
        for event in _history(row.get('delivery_history_json'))['events']
    )


def _continuation_snapshot(snapshot):
    # Keep the claimed envelopes intact for rollback, cancellation and a later failure.
    meta = _json_object(snapshot['metadata_json'])
    kept = {k: meta[k] for k in ('resource_user_context', 'delegated_memory_owner') if k in meta}
    kept['scheduled_provenance'] = {'platform_specific': {}}
    return message_snapshot(session_id=snapshot['session_id'], scope_id=snapshot.get('scope_id'), platform='avibe',
                            source='harness', author='harness', author_name='failure_continuation', message_type='harness',
                            text=TURN_CARRY_LINES['continue'], metadata=kept)


def continuation_batch(
    conn: Connection, head: dict[str, Any], *, held_for: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Only the actual FIFO head may collect the same failed Turn's still waiting letters. ``held_for``: a route that was
    out. What waits for it is no part of the FIFO, and its owner starts it."""
    origin = turn_carry(head) or {}
    if not origin.get('context_input') or head['state'] != 'queued':
        return []
    sid = head['session_id']
    prefix = claimable_fifo_prefix(conn, sid) if held_for is None else [
        delivery_payload(row) for row in outage_holds(conn, held_for) if row['session_id'] == sid]
    if not prefix or prefix[0]['id'] != head['id']:
        return []
    return _continuation_group(conn, head, prefix)


def answered_steer_boundaries(
    conn: Connection, rows: list[dict[str, Any]],
) -> Iterator[tuple[int, list[dict[str, Any]]]]:
    """A same-sender replay must not take a later continuation into its text.

    Preview only: the actual claim still has to reach the FIFO head and prove it again.
    """
    prefix = None
    checked = set()
    for index, row in enumerate(rows):
        carry = turn_carry(row) or {}
        if not carry.get('answered_steer') or carry['source_turn_id'] in checked:
            continue
        checked.add(carry['source_turn_id'])
        if not index:
            continue
        if prefix is None:
            prefix = claimable_fifo_prefix(conn, row['session_id'])
            if [p['id'] for p in prefix[:len(rows)]] != [r['id'] for r in rows]:
                return
        group = _continuation_group(conn, row, prefix[index:])
        if group:
            yield index, group


def _continuation_group(conn, head, prefix):
    sid = head['session_id']
    origin = turn_carry(head)
    group = []
    authority = _delegated_authority_merge_identity(prefix[0]['metadata'])
    # A rewind or compaction after the input may have replaced it. Don't read
    # the checkpoint body or assume the summary kept this particular request.
    floor = 0
    for kind in ('context_return', 'context_compaction'):
        floor = max(floor, conn.scalar(select(agent_events.c.context_seq).where(
            agent_events.c.session_id == sid, agent_events.c.event_type == kind, agent_events.c.context_seq.is_not(None),
        ).order_by(agent_events.c.context_seq.desc()).limit(1)) or 0)
    for payload in prefix:
        if not payload['id'].endswith('~carry') or payload['requires_explicit_retry']:
            continue
        row = get_delivery(conn, payload['id'])
        carry = turn_carry(row) or {}
        if carry.get('source_turn_id') != origin['source_turn_id'] or not carry.get('context_input'):
            continue
        if (payload['scope_id'] != prefix[0]['scope_id']
                or _delegated_authority_merge_identity(payload['metadata']) != authority):
            continue
        if not _carriable_run_ids(conn, row):
            return []
        mid, seq = carry['context_input']
        if seq <= floor or not conn.scalar(select(messages.c.id).where(
            messages.c.id == mid, messages.c.session_id == sid, messages.c.context_seq == seq,
        )):
            return []
        group.append(dict(row, continue_context=True))
    if not group or group[0]['id'] != head['id']:
        return []
    from storage.session_delegations import turn_took_person_input

    source = origin['source_turn_id']
    # An unresolved steer warrants privacy, but is not proof of a person's words for pacing.
    if turn_took_person_input(conn, source):
        group[0]['continues_person_words'] = True
    if group[0].get('continues_person_words') or turn_has_unresolved_steer(conn, source):
        group[0]['continued_person_input'] = True
    return group


def _carry_context(conn, turn, row, snapshot, metadata):
    spec = _json_object(metadata.get('scheduled_provenance')).get('platform_specific') or {}
    if (turn['backend'] != 'vibey' or snapshot.get('platform') != 'avibe' or not row.get('message_id')
            or not isinstance(spec, dict) or spec.get('im_origin') or spec.get('source_kind') == 'harness_failure_report'
            or metadata.get('im_origin') or metadata.get('delegated_memory_owner')
            or spec.get('task_trigger_kind') not in ('agent_run', 'scheduled', 'watch')
            or admitted_authority(snapshot) is not None):
        return None
    mid = row['message_id']
    c = messages.c
    proof = [c.id == mid, c.session_id == turn['session_id']]
    if '"carry_member":' in row['delivery_history_json']:
        proof.append(func.json_type(c.metadata_json, '$.carry_render') == 'object')
    seq = conn.scalar(select(c.context_seq).where(*proof))
    return [mid, seq] if seq else None


def native_restart_superseded(conn: Connection, turn: dict[str, Any]) -> bool:
    """An immediate human input wins. Never claim it on behalf of a lost runner."""
    if any(row["state"] in ("pending_steer", "steering", "reconciling_steer")
           or (row["state"] == "accepted" and row["turn_role"] == "steer")
           for row in deliveries_for_turn(conn, turn["id"])):
        return True
    return conn.execute(select(message_deliveries.c.id).where(
        text(_LIVE_DELIVERY_INDEX_PREDICATE),
        message_deliveries.c.session_id == turn["session_id"],
        message_deliveries.c.state.in_(("reserved", "queued", "pending_steer", "steering", "reconciling_steer")),
        message_deliveries.c.priority.in_(("p0", "p1")),
    ).limit(1)).first() is not None


def native_response_count(conn: Connection, turn: dict[str, Any]) -> int:
    # Native answers have no transcript sequence. Count only committed, attached replies of this Turn.
    return conn.scalar(text(
        'SELECT count(*) FROM messages INDEXED BY ix_messages_turn_id '
        f'WHERE ({MESSAGE_TURN_ID_SQL}) = :turn AND session_id = :session '
        "AND author = 'agent' AND type IN ('assistant','output','result') AND length(content_text) > 0 "
        "AND json_extract(metadata_json, '$.detached') IS NOT 1"
    ), {'turn': turn['id'], 'session': turn['session_id']})


def _last_carry_response(conn: Connection, turn: dict[str, Any]) -> int:
    # A tool call is part of its assistant response. Its result alone may
    # follow a later steer that the model never saw. Seek the Turn once;
    # unary + keeps Session-wide indexes out of the max() query.
    return conn.scalar(text(
        'SELECT max(context_seq) FROM messages '
        f'WHERE ({MESSAGE_TURN_ID_SQL}) = :turn AND +session_id = :session '
        "AND +type IN ('assistant','output','result','error')"
    ), {'turn': turn['id'], 'session': turn['session_id']}) or 0


def _unread(conn: Connection, turn: dict[str, Any], row: Mapping[str, Any], provenance: Mapping[str, Any]) -> bool:
    """Whether a Stop came before the model had this input.

    The run names the last input the model had begun to answer. Without its word, after a kill,
    the last response decides. In doubt it is unread: an answer too many costs less than none.
    """
    seq = conn.scalar(select(messages.c.context_seq).where(messages.c.id == row["message_id"]))
    return seq is None or seq > max(provenance.get(READ_THROUGH_KEY) or 0, _last_carry_response(conn, turn))


def carry_accepted_inputs(
    conn: Connection, turn: dict[str, Any], rows: list[dict[str, Any]], *, late: bool = False, quota_owned: bool = False,
) -> dict[str, Any]:
    """Under the terminal writer: what a failed or stopped Turn accepted is not lost.

    Provider failures carry Harness inputs, including the initiating one. A Stop
    or other failure carries collateral inputs only. Repeated provider failures
    park the input without asking its sender to submit it again. A Stop of Vibey
    carries exactly what it had not read, a person's words too: they stopped one
    piece of work, not what they said meanwhile. The copy takes the original's
    place in the model's view (``storage.carry_projection``).

    ``late``: a steer whose receipt arrived after its Turn had ended. The same
    rules apply; the notices it owes are left in ``conn.info`` for the Turn owner
    to write in the same transaction (``SessionTurnManager._record_turn_carry_notices``).
    """
    turn_id = str(turn["id"])
    reason = _carry_reason(turn)
    # A failure or a restart can win over a person's Stop. What was unread waits all the same.
    if turn["backend"] == "vibey" and reason == "failed" and person_stop_origin(turn):
        reason = "stopped"
    stopped = turn["backend"] == "vibey" and reason in {"stopped", "stopped_unattributed"}
    parked_runs: dict[str, dict[str, Any]] = {}
    exhausted_input_ids: list[str] = []
    exhausted_inputs: dict[str, dict[str, Any]] = {}
    exhausted_runs: dict[str, dict[str, Any]] = {}
    outage_runs: dict[str, dict[str, Any]] = {}
    retained_run_ids: list[str] = []
    evidence = _json_object(turn.get("terminal_evidence_json"))
    late_owner = None
    owner = None
    ending = evidence.get("ending")
    if (late and isinstance(ending, dict) and ending.get("turn_id") == turn_id
            and ending.get("cause") == "quota_cut" and ending.get("quota_delivery_id")):
        # A later wait in this Session cannot take over this Turn's steers.
        # A retired wait cannot take them either. Acceptance consumes the key
        # but preserves the owner's authority in its materialized Message.
        owner = get_delivery(conn, ending["quota_delivery_id"])
        if (owner and owner["session_id"] == turn["session_id"]
                and owner["state"] in {"queued", "claimed", "accepted"}):
            late_owner = message_for_delivery(conn, owner) if owner["message_id"] else owner["snapshot_json"]
    provenance = _json_object(evidence.get("output_provenance"))
    recorded_outage = reason == "failed" and provenance.get("unprocessed_model_route_failure") is True
    initial = get_delivery(conn, turn["initial_delivery_id"])
    trial = outage_trial_claim(initial, turn_id) if initial else None
    outage = recorded_outage
    if outage:
        # The Hub records possible model output cumulatively. Also check the
        # Turn's own durable reply and tool trace; a later refusal cannot
        # make an already-used input safe to send again.
        outage = turn_last_reply(conn, turn_id) is None and not conn.execute(
            select(agent_events.c.id).where(
                agent_events.c.turn_id == turn_id, agent_events.c.event_type == "tool_call",
            ).limit(1)
        ).first()
    owns_outage_failure = trial is not None or recorded_outage
    provider_failed = reason == "failed" and (outage or (
        not owns_outage_failure and provenance.get("error_kind") in TRANSIENT_FAILURE_KINDS
    ))
    if reason == "failed":
        if initial and initial.get("message_id"):
            user_started = conn.execute(select(messages.c.author).where(messages.c.id == initial["message_id"])).scalar() == "user"
            if user_started:
                reason = "failed_user"
    ordinary = (reason in ('failed', 'failed_user') and not owns_outage_failure and not quota_owned
                and not str(turn.get('initial_delivery_id')).startswith('~quota_')
                and _json_object(ending).get('cause') != 'quota_cut')
    last_response = None
    for row in sorted(rows, key=lambda item: (item.get("turn_position") or 0, str(item["id"]))):
        if row["state"] != "accepted" or row.get("turn_id") != turn_id:
            continue
        history = _history(row["delivery_history_json"])
        envelope = next(
            (event.pop(_CARRY_ENVELOPE_KEY) for event in history["events"] if _CARRY_ENVELOPE_KEY in event), None
        )
        if (envelope is not None and late_owner is not None
                and admitted_authority(envelope[0]) == admitted_authority(late_owner)):
            from storage import quota_callers

            joined = quota_callers.join_late(conn, owner, row, ending)
        else:
            joined = False
        # A refused transfer is not authority to re-enqueue the prompt as a
        # Run-less outage carry. In particular, a replay can reach this writer
        # after the original Run has already been reported terminal.
        closed_quota_input = (
            envelope is not None and not quota_owned and isinstance(ending, dict)
            and ending.get("cause") == "quota_cut" and agent_run_ids_for_delivery(conn, row)
            and not _carriable_run_ids(conn, row)
        )
        snapshot = _json_object(envelope[0]) if envelope is not None else {}
        own_words = _own_words(snapshot)
        personal_steer = own_words and ordinary and turn['backend'] == 'vibey' and row['turn_role'] == 'steer'
        if envelope is not None and (quota_owned or joined or closed_quota_input or own_words and not (stopped or personal_steer)):
            # The accepted input stays in context. The quota owner sends only
            # facts; discard the carry envelope rather than creating a replay.
            conn.execute(update(message_deliveries).where(message_deliveries.c.id == row["id"]).values(
                delivery_history_json=_canonical_json(history),
            ))
            continue
        prior = turn_carry(row) or {}
        eligible = provider_failed or (
            (not owns_outage_failure or reason in {"stopped", "stopped_unattributed", "refreshed"})
            and row["id"] != turn["initial_delivery_id"] and not prior
        )
        # A late-bound initial batch already ran as one prompt. A missing
        # terminal result must not dispatch its other members a second time.
        if row["turn_role"] == "initial" and turn.get("terminal_evidence_kind") == "agent_run_terminal_after_native_dispatch":
            eligible = False
        if stopped and envelope is not None:
            eligible = (row["id"] != turn["initial_delivery_id"] and not continues_context(row)
                        and _unread(conn, turn, row, provenance))
        unread = stopped and eligible
        if (envelope is not None and turn['backend'] == 'vibey' and ordinary and not continues_context(row)
                and (personal_steer or eligible or prior.get('unread') and row['turn_role'] == 'steer')):
            if last_response is None:
                last_response = _last_carry_response(conn, turn)
            seq = conn.scalar(select(messages.c.context_seq).where(messages.c.id == row['message_id']))
            # Older failures did not record the live read boundary. A materialized
            # but unconsumed row is decisive even without that evidence.
            unread = seq is None or ((READ_THROUGH_KEY in provenance or last_response)
                                     and seq > max(last_response, provenance.get(READ_THROUGH_KEY) or 0))
            eligible = eligible or unread
        if own_words and envelope is not None:
            # A read letter can continue as a group; a person's read words
            # belong to the original work, including on a manual Retry.
            eligible = unread and conn.scalar(select(agent_sessions.c.status).where(
                agent_sessions.c.id == turn['session_id'])) != 'archived'
        if not late and _vibey_empty_reply_consumed_input(conn, turn, row, provenance):
            eligible = False
        if envelope is not None and owns_outage_failure and not eligible and reason in {"failed", "failed_user"}:
            outage_runs.update({
                run_id: {"input": str(prior.get("original_id") or row["id"]), "authority": admitted_authority(envelope[0])}
                for run_id in agent_run_ids_for_delivery(conn, row)
            })
        elif (
            envelope is not None and prior and not eligible and not own_words
            and reason in {"failed", "failed_user"}
        ):
            # Its one carry is spent and the next Turn failed too.
            original_id = str(prior.get("original_id") or row["id"])
            exhausted_input_ids.append(original_id)
            run_ids = agent_run_ids_for_delivery(conn, row)
            exhausted_inputs.setdefault(original_id, {
                "input": original_id,
                "snapshot_json": envelope[0],
                "dispatch_text": str(envelope[1] or ""),
                "run_ids": list(run_ids),
                "callback_only": bool(prior.get('answered_steer') and continues_context(row)),
            })
            exhausted_runs.update({
                run_id: {"input": original_id, "authority": admitted_authority(envelope[0])}
                for run_id in run_ids
            })
        if envelope is not None and reason is not None and eligible and (run_ids := _carriable_run_ids(conn, row)) is not None:
            # Consecutive provider failures only: a Stop or other carry starts no count.
            depth = int(prior.get("depth", 0)) + 1 if provider_failed and prior.get("provider") else 1
            metadata = _json_object(snapshot.get("metadata_json"))
            # What went on once as "go on" has been worked on. Whatever fails next, and however often, its text is not sent again.
            continuing = continues_context(row)
            retained = prior.get('context_input') if continuing else (
                _carry_context(conn, turn, row, snapshot, metadata)
                if ordinary and not unread and run_ids and depth <= 3 and (provider_failed or row['turn_role'] == 'steer') else None)
            # Keep the request with the response it preceded, even on a real
            # replay. A shared continuation fact is never the original request.
            keep_request = False
            if (reason in ('failed', 'failed_user') and turn['backend'] == 'vibey'
                    and row['message_id'] and not continuing):
                if last_response is None:
                    last_response = _last_carry_response(conn, turn)
                if last_response:
                    seq = retained[1] if retained else conn.scalar(select(messages.c.context_seq).where(
                        messages.c.id == row['message_id'], messages.c.session_id == turn['session_id'],
                    ))
                    keep_request = seq is not None and seq < last_response
            # A refusal may be about the last letter itself. Only continue earlier work.
            if not provider_failed and not keep_request and not (retained and provenance.get(READ_THROUGH_KEY)):
                retained = None
            # Carry this distinction through passing errors, not through a real replay after a checkpoint.
            answered_steer = retained and (not provider_failed or (continuing and prior.get('answered_steer')))
            if own_words:
                # They stand in the chat already. The copy is read, not shown.
                snapshot["type"] = "agent_initiated"
            else:
                metadata[TURN_CARRY_METADATA_KEY] = reason
            # Its Message is new, and a native identity (``agent_run:<id>``, an IM
            # message id) belongs to one Message: the carry has none. The original is
            # kept for provenance only, never read as a Run id or a reaction target.
            native = str(snapshot.get("native_message_id") or "").strip()
            if native:
                metadata.setdefault("carried_native_message_id", native)
            snapshot["native_message_id"] = None
            snapshot["metadata_json"] = _canonical_json(metadata)
            carried_id = str(row["id"]) + "~carry"
            # The original's time keeps its place in the queue, ahead of later inputs.
            insert_delivery(
                conn, delivery_id=carried_id, session_id=str(row["session_id"]),
                # P0 has spent its interrupt; only P1 and P3 are claimable in the queue.
                priority='p1' if unread and row['priority'] in ('p0', 'p1') else 'p3', state='queued',
                snapshot=snapshot, dispatch_text=str(envelope[1] or ""), now=row["submitted_at"],
                history_event=next(
                    (event for event in history["events"] if event.get("kind") == "admission"), None
                ),
            )
            outage_route_fact = provenance.get("outage_route") if outage else None
            route = (tuple(outage_route_fact) if isinstance(outage_route_fact, list)
                     and len(outage_route_fact) == 2 and all(isinstance(item, str) and item for item in outage_route_fact)
                     else None)
            episode = mark_outage_route_waiting(conn, route) if route is not None else None
            carried = get_delivery(conn, carried_id)
            cas_delivery(
                conn, carried_id, expected_version=int(carried["version"]), expected_states=("queued",), values={},
                history_event={
                    "kind": TURN_CARRY_HISTORY_KIND, "source_turn_id": turn_id,
                    "original_id": prior.get("original_id", row["id"]), "reason": reason,
                    "depth": depth, "provider": provider_failed,
                    **({'context_input': retained} if retained else {}),
                    **({'answered_steer': True} if answered_steer else {}),
                    **({'keep_request': True} if keep_request else {}),
                    **({'unread': True} if unread else {}),
                    "outage_route": outage_route_fact, "outage_episode": episode,
                    "wait_for_input": outage or (provider_failed and depth > 3),
                },
            )
            if outage:
                if route is None and (fallback := outage_route(conn, get_delivery(conn, carried_id))) is not None:
                    mark_outage_route_waiting(conn, fallback)
                if route is not None or fallback is not None:
                    retained_run_ids.extend(run_ids)
            _rebind_runs(conn, run_ids, carried_id, source_turn_id=turn_id)
            if late:
                conn.info[LATE_CARRY_CREATED_KEY] = True
            if provider_failed and depth == 4 and not outage:
                # Parked from now on; its senders are told once, here.
                parked_runs.update({
                    run_id: {"input": str(prior.get("original_id") or row["id"]), "authority": admitted_authority(envelope[0])}
                    for run_id in run_ids
                })
        if envelope is not None:
            conn.execute(update(message_deliveries).where(message_deliveries.c.id == row["id"]).values(
                delivery_history_json=_canonical_json(history),
            ))
    result = {
        "parked_runs": parked_runs, "exhausted_input_ids": exhausted_input_ids,
        "exhausted_inputs": exhausted_inputs,
        "exhausted_runs": exhausted_runs,
        "outage_runs": outage_runs,
        "outage_trial": trial,
        "outage_retained_run_ids": retained_run_ids,
    }
    if late and (parked_runs or exhausted_input_ids or outage_runs):
        owed = conn.info.setdefault(LATE_CARRY_NOTICES_KEY, {})
        entry = owed.setdefault(turn_id, {
            "parked_runs": {}, "exhausted_input_ids": [], "exhausted_inputs": {}, "exhausted_runs": {},
            "outage_runs": {}, "outage_retained_run_ids": [],
        })
        entry["parked_runs"].update(parked_runs)
        entry["exhausted_input_ids"].extend(exhausted_input_ids)
        entry["exhausted_inputs"].update(exhausted_inputs)
        entry["exhausted_runs"].update(exhausted_runs)
        entry["outage_runs"].update(outage_runs)
        entry["outage_retained_run_ids"].extend(retained_run_ids)
    return result


def run_ids_carried_from(conn: Connection, run_ids: Iterable[str], turn_id: str) -> set[str]:
    """The Runs whose inputs this Turn's end carried on: no longer this Turn's to settle."""
    normalized = sorted({str(run_id) for run_id in run_ids if str(run_id or "").strip()})
    if not normalized or not turn_id:
        return set()
    carried: set[str] = set()
    for run_id, delivery_id in conn.execute(
        select(agent_runs.c.id, agent_runs.c.delivery_id).where(agent_runs.c.id.in_(normalized))
    ).all():
        delivery = get_delivery(conn, str(delivery_id or "")) if delivery_id else None
        if delivery is not None and turn_carry(delivery) is not None and delivery.get("turn_id") != turn_id:
            carried.add(str(run_id))
    return carried


def runs_carried_from_turn(
    conn: Connection, turn_id: str, run_rows: Iterable[Mapping[str, Any]], provenance: Mapping[str, Any],
    *, predict: bool = True,
) -> set[str]:
    """The Runs a failing Turn's own failure must not settle: they go on with its replay.

    Read under the writer the failure is recorded with. A held trial waits for
    its terminal writer to decide replay safety and write any action summary.
    After the Turn's end the Run's Delivery says where it went. Runs left with
    the Turn settle from its terminal snapshot, as a late accepted Run does
    (``_reconcile_terminal_agent_runs``).
    """
    turn = get_turn(conn, turn_id)
    if turn is None:
        return set()
    trial = any(is_outage_trial(row, turn_id) for row in initial_deliveries_for_turn(conn, turn_id))
    provider_failed = (
        trial or provenance.get("unprocessed_model_route_failure") is True
        or provenance.get("error_kind") in TRANSIENT_FAILURE_KINDS
    )
    carried: set[str] = set()
    for run in run_rows:
        delivery = get_delivery(conn, str(run["delivery_id"] or "")) if run["delivery_id"] else None
        if delivery is None:
            continue
        # On a classified cut, defer the entire accepted set to the one
        # decision at terminal CAS (including cancellation and savepoint
        # rollback). The immutable snapshot settles any non-transfers.
        if (predict and provenance.get("quota_candidate") and turn["state"] != "terminal"
                and (delivery.get("turn_id") == turn_id or delivery.get("current_target_turn_id") == turn_id)):
            carried.add(str(run["id"]))
            continue
        source = failure_retry_binding(delivery) or turn_carry(delivery) or {}
        if source.get("source_turn_id") == turn_id or (
            turn_carry(delivery) is not None and delivery.get("turn_id") != turn_id
        ):
            # Carried on, by this Turn or an earlier one (a replayed grandparent's
            # output included): only the Turn now holding the input may end its Run,
            # whatever the output says (#4010 review).
            carried.add(str(run["id"]))
        elif (
            predict and not run["cancel_requested"] and turn["state"] != "terminal"
            and delivery.get("turn_id") == turn_id and delivery["state"] == "accepted"
        ):
            events = _history(delivery["delivery_history_json"])["events"]
            eligible = provider_failed or (delivery["id"] != turn["initial_delivery_id"] and not source)
            if (
                eligible and any(_CARRY_ENVELOPE_KEY in event for event in events)
                and not _vibey_empty_reply_consumed_input(conn, turn, delivery, provenance)
            ):
                carried.add(str(run["id"]))
    return carried


# The predicates of the partial indexes that migration 0044 built over live rows
# only, verbatim. Session Turns and Deliveries accumulate with every Turn ever run,
# and SQLite uses a partial index only when the query states its predicate -- never
# through bound parameters -- so the reads that must stay bounded by live work spell
# them out (#2706).
_LIVE_TURN_INDEX_PREDICATE = "state in ('starting','active')"
_WAITING_TURN_INDEX_PREDICATE = "state = 'waiting'"
_LIVE_DELIVERY_INDEX_PREDICATE = (
    "state in ('reserved','queued','claimed','pending_steer','steering','reconciling_steer')"
)


def recovery_turns(conn: Connection, session_id: str | None = None) -> list[dict[str, Any]]:
    # One arm per partial index: an OR of the two predicates would scan the table.
    arms = []
    for predicate in (_WAITING_TURN_INDEX_PREDICATE, _LIVE_TURN_INDEX_PREDICATE):
        arm = select(session_turns).where(text(predicate))
        if session_id:
            arm = arm.where(session_turns.c.session_id == session_id)
        arms.append(arm)
    turns = union_all(*arms).subquery()
    return [
        dict(row)
        for row in conn.execute(select(turns).order_by(turns.c.created_at, turns.c.id)).mappings()
    ]


def unresolved_deliveries(conn: Connection, session_id: str | None = None) -> list[dict[str, Any]]:
    query = select(message_deliveries).where(
        message_deliveries.c.state.in_(FENCE_STATES + ("claimed",)),
        text(_LIVE_DELIVERY_INDEX_PREDICATE),
    )
    if session_id:
        query = query.where(message_deliveries.c.session_id == session_id)
    return [dict(row) for row in conn.execute(query.order_by(message_deliveries.c.submitted_at, message_deliveries.c.id)).mappings()]


def recoverable_reservations(
    conn: Connection,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Pre-write producer reservations safe to re-enter through admission."""

    query = select(message_deliveries, literal_column("rowid").label("seq")).where(
        message_deliveries.c.state == "reserved",
        text(_LIVE_DELIVERY_INDEX_PREDICATE),
    )
    if session_id:
        query = query.where(message_deliveries.c.session_id == session_id)
    # Restart wakes reservations serially. It must not wait on an earlier
    # input whose wake is itself later in this loop (e.g. tied timestamps).
    # Only permute each partner's ordinary P1 slots, never other priorities.
    reservations = []
    slots: dict[str, list[tuple[int, int]]] = {}
    for row in conn.execute(query.order_by(message_deliveries.c.submitted_at, message_deliveries.c.id)).mappings():
        delivery = dict(row)
        seq = delivery.pop("seq")
        if delivery["priority"] == "p1" and _partner_admission(delivery, conn=conn):
            slots.setdefault(delivery["session_id"], []).append((seq, len(reservations)))
        reservations.append(delivery)
    for group in slots.values():
        ordered = [reservations[i] for _, i in sorted(group)]
        for (_, i), delivery in zip(group, ordered):
            reservations[i] = delivery
    return reservations


def session_ids_with_live_turns(conn: Connection) -> set[str]:
    return {
        str(value)
        for value in conn.execute(
            select(session_turns.c.session_id).where(text(_LIVE_TURN_INDEX_PREDICATE)).distinct()
        ).scalars()
    }


def session_has_turn_history(conn: Connection, session_id: str) -> bool:
    return (
        conn.execute(
            select(session_turns.c.id).where(session_turns.c.session_id == session_id).limit(1)
        ).first()
        is not None
    )


def active_runtime_session_ids_for_backend(conn: Connection, backend: str) -> set[str]:
    return {
        str(value)
        for value in conn.execute(
            select(session_turns.c.session_id)
            .where(session_turns.c.backend == backend)
            .where(session_turns.c.state == "active")
            .distinct()
        ).scalars()
    }


def live_turns_for_backend_sessions(
    conn: Connection,
    backend: str,
    session_ids: set[str],
) -> list[dict[str, Any]]:
    if not session_ids:
        return []
    return [
        dict(row)
        for row in conn.execute(
            select(session_turns)
            .where(session_turns.c.backend == backend)
            .where(session_turns.c.session_id.in_(session_ids))
            .where(session_turns.c.state.in_(TURN_OWNER_STATES))
        ).mappings()
    ]


def delivery_for_turn(conn: Connection, turn_id: str) -> dict[str, Any] | None:
    turn = get_turn(conn, turn_id)
    return get_delivery(conn, str((turn or {}).get("initial_delivery_id") or ""))


def initial_deliveries_for_turn(conn: Connection, turn_id: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            select(message_deliveries)
            .where(message_deliveries.c.turn_id == turn_id)
            .where(message_deliveries.c.turn_role == "initial")
            .order_by(message_deliveries.c.turn_position, message_deliveries.c.id)
        ).mappings()
    ]


@track_read_op("turn_history")
def historical_initial_deliveries(conn: Connection, turn: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Recover the exact native-start batch after its current membership was cleared."""
    attempt_id = turn.get("start_attempt_id")
    if turn["state"] != "terminal" or not attempt_id:
        return []
    c = message_deliveries.c
    candidates = conn.execute(select(message_deliveries).where(
        c.session_id == turn["session_id"],
        # A cheap prefilter, not proof. The exact structural match follows.
        func.instr(c.delivery_history_json, attempt_id) > 0,
    )).mappings().all()
    by_position: dict[int, dict[str, Any]] = {}
    for row in candidates:
        for event in _history(row["delivery_history_json"])["events"]:
            if not isinstance(event, dict) or (
                event.get("kind"), event.get("turn_id"), event.get("attempt_id")
            ) != ("start", turn["id"], attempt_id):
                continue
            outcome = event.get("outcome")
            if outcome not in {"opened", "claimed", "claimed_after_interrupt"}:
                continue
            position = 0 if outcome == "opened" else event.get("position")
            if type(position) is not int or position < 0 or position in by_position:
                return []
            by_position[position] = dict(row)
    if sorted(by_position) != list(range(len(by_position))):
        return []
    return list(by_position[position] for position in range(len(by_position)))


def message_for_delivery(conn: Connection, delivery: dict[str, Any]) -> dict[str, Any] | None:
    message_id = str(delivery.get("message_id") or "")
    return _one(conn, select(messages).where(messages.c.id == message_id)) if message_id else None


def queued_session_ids_without_live_turns(
    conn: Connection,
    session_id: str | None = None,
) -> list[str]:
    live = select(session_turns.c.id).where(
        session_turns.c.session_id == message_deliveries.c.session_id,
        live_turn_predicate(),
    ).exists()
    query = (
        select(message_deliveries.c.session_id)
        .join(agent_sessions, agent_sessions.c.id == message_deliveries.c.session_id)
        .where(message_deliveries.c.state == "queued")
        .where(agent_sessions.c.status == "active")
        .where(~live)
    )
    if session_id:
        query = query.where(message_deliveries.c.session_id == session_id)
    return [str(value) for value in conn.execute(query.distinct()).scalars()]


def retire_queued(conn: Connection, session_id: str, delivery_id: str) -> bool:
    delivery = get_delivery(conn, delivery_id)
    if (
        delivery is None
        or delivery["session_id"] != session_id
        or delivery["state"] != "queued"
        or is_quota_row(delivery)
    ):
        return False
    updated = cas_delivery(
        conn,
        delivery_id,
        expected_version=int(delivery["version"]),
        expected_states=("queued",),
        values={"state": "retired", "retired_at": utc_now_iso()},
        history_event={"kind": "retire", "reason": "queue_remove"},
    )
    return updated is not None


def retire_queued_for_resubmission(
    conn: Connection,
    session_id: str,
    delivery_id: str,
    *,
    expected_dedupe_key: str,
) -> bool:
    """Retire a recovered primary row and release its native dedupe claim."""

    delivery = get_delivery(conn, delivery_id)
    if (
        delivery is None
        or delivery["session_id"] != session_id
        or delivery["state"] != "queued"
        or delivery.get("dedupe_key") != expected_dedupe_key
        or delivery.get("current_attempt_id") is not None
    ):
        return False
    updated = cas_delivery(
        conn,
        delivery_id,
        expected_version=int(delivery["version"]),
        expected_states=("queued",),
        values={
            "state": "retired",
            "retired_at": utc_now_iso(),
            "dedupe_key": None,
        },
        history_event={
            "kind": "retire",
            "reason": "agent_run_recovery_resubmit",
            "released_dedupe_key": expected_dedupe_key,
        },
    )
    return updated is not None


def agent_run_ids_for_delivery(
    conn: Connection,
    delivery: dict[str, Any],
) -> list[str]:
    """Return the Agent Runs operationally represented by one Delivery."""

    delivery_id = str(delivery.get("id") or "").strip()
    if not delivery_id:
        return []
    return [
        str(run_id)
        for run_id in conn.execute(
            select(agent_runs.c.id)
            .where(agent_runs.c.delivery_id == delivery_id)
            .order_by(agent_runs.c.created_at, agent_runs.c.id)
        ).scalars()
    ]


def accepted_agent_run_ids_for_turn(conn: Connection, turn_id: str) -> list[str]:
    """Return every accepted Agent Run participant owned by an exact Turn."""

    run_ids: list[str] = []
    for delivery in deliveries_for_turn(conn, turn_id):
        if (
            delivery.get("state") != "accepted"
            or delivery.get("turn_id") != turn_id
        ):
            continue
        for run_id in agent_run_ids_for_delivery(conn, delivery):
            if run_id not in run_ids:
                run_ids.append(run_id)
    return run_ids


def terminal_successors(
    conn: Connection, run_ids: list[str], source_turn_id: str,
) -> list[tuple[dict[str, Any], list[str]]]:
    """A late receipt can bind a Run to an already completed quota input."""
    by_turn: dict[str, list[str]] = {}
    for run_id, successor in conn.execute(select(agent_runs.c.id, message_deliveries.c.turn_id).select_from(
        agent_runs.join(message_deliveries, agent_runs.c.delivery_id == message_deliveries.c.id)
    ).where(agent_runs.c.id.in_(run_ids), message_deliveries.c.state == "accepted",
            message_deliveries.c.turn_id != source_turn_id)):
        by_turn.setdefault(successor, []).append(run_id)
    return [(turn, ids) for tid, ids in by_turn.items() if (turn := get_turn(conn, tid)) and turn["state"] == "terminal"]


def agent_run_input_reached_turn(
    conn: Connection,
    *,
    run_id: str,
    turn_id: str,
) -> tuple[bool, str]:
    """Whether canceling ``run_id`` must stop the exact live Turn.

    One live Turn is one backend process turn: every initial, batched, or
    steered input written into it shares that process, so no single Run can be
    withdrawn from it. Canceling any Run whose input may have reached the Turn
    therefore stops the whole Turn, exactly like Session Stop. Only inputs
    proven outside the Turn (queued, pending steer, a waiting replacement) are
    canceled alone. A replacement already interrupting the Turn keeps its own
    authority. The caller holds SQLite's writer reservation while asking, so no
    participant can change between this proof and the P0 control-slot write.
    """

    normalized_run_id = str(run_id or "").strip()
    normalized_turn_id = str(turn_id or "").strip()
    if not normalized_run_id or not normalized_turn_id:
        return False, "missing_run_turn_identity"
    turn = get_turn(conn, normalized_turn_id)
    if turn is None or turn.get("state") not in TURN_OWNER_STATES:
        return False, "turn_not_active"
    row = conn.execute(
        select(
            message_deliveries.c.session_id,
            message_deliveries.c.state,
            message_deliveries.c.turn_id,
            message_deliveries.c.current_target_turn_id,
        )
        .select_from(
            agent_runs.join(
                message_deliveries,
                message_deliveries.c.id == agent_runs.c.delivery_id,
            )
        )
        .where(agent_runs.c.id == normalized_run_id)
        .limit(1)
    ).mappings().first()
    if row is None:
        return False, "run_delivery_missing"
    if str(row["session_id"] or "") != str(turn["session_id"] or ""):
        return False, "run_session_mismatch"
    in_turn = (
        str(row["turn_id"] or "") == normalized_turn_id
        and row["state"] in {"claimed", "accepted"}
    ) or (
        str(row["current_target_turn_id"] or "") == normalized_turn_id
        and row["state"] in {"steering", "reconciling_steer"}
    )
    if not in_turn:
        return False, "run_not_owned_by_turn"
    # Only an accepted replacement owns the Turn's end; before its receipt the
    # caller waits for it, and a refusal leaves this Run to stop the Turn.
    if (
        turn.get("control_mode") == "replace"
        and turn.get("control_state") == "waiting_terminal"
    ):
        successor_turn_id = str(turn.get("control_successor_turn_id") or "")
        successor_delivery_id = str(
            turn.get("control_successor_delivery_id") or ""
        )
        successor = get_turn(conn, successor_turn_id)
        successor_delivery = get_delivery(conn, successor_delivery_id)
        if (
            successor is not None
            and successor["state"] == "waiting"
            and successor["session_id"] == turn["session_id"]
            and successor["initial_delivery_id"] == successor_delivery_id
            and successor_delivery is not None
            and successor_delivery["state"] == "interrupt_waiting"
            and successor_delivery["session_id"] == turn["session_id"]
            and successor_delivery["turn_id"] == successor_turn_id
            and successor_delivery["turn_role"] == "initial"
        ):
            return False, "turn_has_replacement_successor"
        return False, "turn_replacement_unresolved"
    return True, "run_input_in_turn"


def retire_queued_with_run(
    conn: Connection,
    session_id: str,
    delivery_id: str,
) -> bool:
    """Retire an exact queued Delivery and its held Agent Run atomically."""

    delivery = get_delivery(conn, delivery_id)
    if (
        delivery is None
        or delivery["session_id"] != session_id
        or delivery["state"] != "queued"
        or is_quota_row(delivery)
    ):
        return False
    run_ids = agent_run_ids_for_delivery(conn, delivery)
    if run_ids:
        from storage.background import (
            cancel_queued_agent_run_delivery_in_connection,
        )
        if len(run_ids) != 1:
            return False
        if not cancel_queued_agent_run_delivery_in_connection(
            conn,
            run_ids[0],
            session_id=session_id,
            delivery_id=delivery_id,
        ):
            return False
    return retire_queued(conn, session_id, delivery_id)


def retire_waiting_successor(
    conn: Connection,
    session_id: str,
    delivery_id: str,
    *,
    reason: str,
) -> bool:
    """Retire an ``interrupt_waiting`` replacement Delivery and unlink its predecessor after its Turn is terminal."""
    delivery = get_delivery(conn, delivery_id)
    if (
        delivery is None
        or delivery["session_id"] != session_id
        or delivery["state"] != "interrupt_waiting"
        or is_quota_row(delivery)
    ):
        return False
    successor_turn_id = str(delivery.get("turn_id") or "")
    if successor_turn_id:
        successor = get_turn(conn, successor_turn_id)
        if (
            successor is None
            or successor["session_id"] != session_id
            or successor["initial_delivery_id"] != delivery_id
            or delivery.get("turn_role") != "initial"
            or successor["state"] != "terminal"
            or successor["terminal_outcome"] != "not_written"
            or successor["settled_by"] != reason
            or successor["terminal_evidence_kind"] != reason
        ):
            return False
    run_ids = agent_run_ids_for_delivery(conn, delivery)
    if run_ids:
        from storage.background import cancel_queued_agent_run_delivery_in_connection

        if len(run_ids) != 1:
            return False
        if not cancel_queued_agent_run_delivery_in_connection(
            conn,
            run_ids[0],
            session_id=session_id,
            delivery_id=delivery_id,
        ):
            return False
    retired = cas_delivery(
        conn,
        delivery_id,
        expected_version=int(delivery["version"]),
        expected_states=("interrupt_waiting",),
        values={
            "state": "retired",
            "retired_at": utc_now_iso(),
            "turn_id": None,
            "turn_role": None,
            "turn_position": None,
        },
        history_event={"kind": "retire", "reason": reason},
    )
    if retired is None:
        raise RuntimeError(f"retire_waiting_successor lost delivery {delivery_id}")
    if successor_turn_id:
        predecessor = _one(
            conn,
            select(session_turns)
            .where(session_turns.c.session_id == session_id)
            .where(session_turns.c.control_successor_delivery_id == delivery_id)
            .where(session_turns.c.control_successor_turn_id == successor_turn_id)
            .order_by(session_turns.c.created_at.desc(), session_turns.c.id.desc())
            .limit(1),
        )
        if predecessor is not None:
            predecessor_values: dict[str, Any] = {
                "control_successor_delivery_id": None,
                "control_successor_turn_id": None,
            }
            if predecessor["state"] == "terminal":
                predecessor_values["control_mode"] = None
            elif predecessor.get("control_state") == "pending":
                predecessor_values.update(
                    control_state=None,
                    control_mode=None,
                    control_attempt_id=None,
                    control_expected_native_turn_id=None,
                    control_receipt_outcome=None,
                    control_receipt_json="{}",
                )
            else:
                predecessor_values["control_mode"] = "stop_only"
            unlinked = cas_turn(
                conn,
                str(predecessor["id"]),
                expected_version=int(predecessor["version"]),
                expected_states=(str(predecessor["state"]),),
                values=predecessor_values,
            )
            if unlinked is None:
                raise RuntimeError(f"retire_waiting_successor lost predecessor unlink on {predecessor['id']}")
    return True


def recoverable_terminal_turn_agent_run_owners(
    conn: Connection,
    session_id: str | None = None,
) -> list[tuple[dict[str, Any], list[str]]]:
    """Terminal Turns that may still owe their accepted Agent Runs a settlement.

    Recovery acts on a terminal Turn only when one of its accepted Runs is still
    queued or running, or carries a pending owed failure notice (the legacy per-Run
    notice it re-attributes). Every other terminal Turn is history: reading them all,
    as this used to, grew with every Turn ever run and held the controller loop at
    start (#2706). So the read starts from those Runs, through indexed seeks
    (``ix_agent_runs_status_created``, ``ix_agent_runs_owed_notice``), and joins
    outward to the terminal Turns that accepted them. Each Turn still comes back with
    ALL its accepted participants.
    """

    from storage.background import NOTICE_PENDING, OWED_NOTICE_STATE_SQL, RUN_STATUS_ALIASES
    from storage.messages_service import _supports_materialized_cte

    materialized = "MATERIALIZED" if _supports_materialized_cte(conn) else ""

    live_statuses = sorted(
        {"queued", "running"}
        | {raw for raw, public in RUN_STATUS_ALIASES.items() if public in {"queued", "running"}}
    )
    # Neither accepted Delivery lookup should drive this join. Deduplicate
    # Turns before expanding back to all participants (even settled siblings).
    # Unary + keeps the state-only index out of both lookup decisions.
    # Equal range bounds are an equality, but avoid ANALYZE pricing the
    # pending seek like the dominant NULL key when no notices are owed.
    query = text(f"""
        WITH candidate_deliveries AS {materialized} (
            SELECT delivery_id FROM agent_runs WHERE unlikely(status IN :live)
            UNION ALL
            SELECT delivery_id FROM agent_runs WHERE ({OWED_NOTICE_STATE_SQL}) BETWEEN :pending AND :pending
        ), recoverable_turns AS {materialized} (
            SELECT DISTINCT d.turn_id
            FROM candidate_deliveries
            CROSS JOIN message_deliveries d ON d.id = candidate_deliveries.delivery_id
            WHERE +d.state = 'accepted'
        )
        SELECT t.id AS turn_id, t.initial_delivery_id, t.terminal_outcome, t.settled_by, t.terminal_evidence_kind,
               t.terminal_evidence_json, t.terminal_at, agent_runs.id AS run_id
        FROM recoverable_turns
        CROSS JOIN session_turns t ON t.id = recoverable_turns.turn_id
        CROSS JOIN message_deliveries d ON d.turn_id = t.id
        CROSS JOIN agent_runs ON agent_runs.delivery_id = d.id
        WHERE t.state = 'terminal' AND +d.state = 'accepted'
          AND (:session_id IS NULL OR t.session_id = :session_id)
        ORDER BY t.terminal_at, t.id
    """).bindparams(bindparam("live", live_statuses, expanding=True))
    owners: dict[str, tuple[dict[str, Any], list[str]]] = {}
    rows = conn.execute(query, {"pending": NOTICE_PENDING, "session_id": session_id or None}).mappings()
    for row in rows:
        turn_id = str(row["turn_id"])
        run_id = str(row["run_id"])
        owner = owners.setdefault(
            turn_id,
            (
                {
                    "id": turn_id,
                    # Settlement keeps a private topic answer out of the Run by its start.
                    "initial_delivery_id": row["initial_delivery_id"],
                    "terminal_outcome": row["terminal_outcome"],
                    "settled_by": row["settled_by"],
                    "terminal_evidence_kind": row["terminal_evidence_kind"],
                    "terminal_evidence_json": row["terminal_evidence_json"],
                },
                [],
            ),
        )
        if run_id not in owner[1]:
            owner[1].append(run_id)
    return list(owners.values())


def retire_reserved(
    conn: Connection,
    session_id: str,
    delivery_id: str,
    *,
    reason: str,
) -> bool:
    """Retire only a producer reservation that no executor has claimed."""

    delivery = get_delivery(conn, delivery_id)
    if (
        delivery is None
        or delivery["session_id"] != session_id
        or delivery["state"] != "reserved"
        or delivery.get("current_attempt_id")
    ):
        return False
    updated = cas_delivery(
        conn,
        delivery_id,
        expected_version=int(delivery["version"]),
        expected_states=("reserved",),
        values={"state": "retired", "retired_at": utc_now_iso()},
        history_event={"kind": "retire", "reason": reason},
    )
    return updated is not None


def retire_not_written(
    conn: Connection, session_id: str, delivery_id: str, *, reason: str, inline_return: str | None = None,
    stopped_by: str | None = None, withdrawn: bool = False,
) -> bool:
    delivery = get_delivery(conn, delivery_id)
    if (
        delivery is None
        or delivery["session_id"] != session_id
        or policy_for(str(delivery["state"])).run_cancel != "retire"
    ):
        return False
    updated = cas_delivery(
        conn,
        delivery_id,
        expected_version=int(delivery["version"]),
        expected_states=(str(delivery["state"]),),
        values={
            "state": "retired",
            "retired_at": utc_now_iso(),
            "turn_id": None,
            "turn_role": None,
            "turn_position": None,
            "current_attempt_id": None,
            "current_attempt_kind": None,
            "current_target_turn_id": None,
            "current_expected_native_turn_id": None,
            "current_receipt_outcome": None,
            "current_receipt_json": "{}",
            "current_attempt_opened_at": None,
            **({"snapshot_json": None, "dispatch_text": None} if withdrawn else {}),
        },
        history_event={"kind": "retire", "reason": reason},
        inline_return=inline_return,
        stopped_by=stopped_by,
    )
    return updated is not None


def retire_for_run_cancellation(
    conn: Connection,
    session_id: str,
    delivery_id: str,
    *,
    inline_return: str | None = None,
    stopped_by: str | None = None,
) -> bool:
    """Retire an exact Run input only when its state proves no native side effect."""

    delivery = get_delivery(conn, delivery_id)
    if delivery and delivery["session_id"] == session_id and is_quota_row(delivery):
        from storage.quota_continuations import pending
        from storage.quota_callers import participants

        owner = pending(conn, session_id)
        if not owner or owner["state"] != "queued" or delivery_id not in participants(owner):
            return False
        delivery_id = owner["id"]
    if retire_not_written(
        conn,
        session_id,
        delivery_id,
        reason="agent_run_canceled_before_native_write",
        inline_return=inline_return,
        stopped_by=stopped_by,
    ):
        # Retiring one Run ends that wait, not the outage. Keep the Session's
        # first-alert receipt (including a still-owed push), just as for Stop.
        return True
    delivery = get_delivery(conn, delivery_id)
    if (
        delivery is None
        or delivery["session_id"] != session_id
        or delivery["state"] != "interrupt_waiting"
    ):
        return False
    successor_turn_id = str(delivery.get("turn_id") or "")
    successor = get_turn(conn, successor_turn_id)
    if (
        successor is None
        or successor["session_id"] != session_id
        or successor["state"] != "terminal"
        or successor["initial_delivery_id"] != delivery_id
        or successor["terminal_outcome"] != "not_written"
        or successor["settled_by"] != "agent_run_canceled"
        or successor["terminal_evidence_kind"] != "replacement_run_canceled"
    ):
        return False
    predecessor = _one(
        conn,
        select(session_turns)
        .where(session_turns.c.session_id == session_id)
        .where(session_turns.c.control_successor_delivery_id == delivery_id)
        .where(session_turns.c.control_successor_turn_id == successor_turn_id)
        .order_by(session_turns.c.created_at.desc(), session_turns.c.id.desc())
        .limit(1),
    )
    retired = cas_delivery(
        conn,
        delivery_id,
        expected_version=int(delivery["version"]),
        expected_states=("interrupt_waiting",),
        values={
            "state": "retired",
            "retired_at": utc_now_iso(),
            "turn_id": None,
            "turn_role": None,
            "turn_position": None,
        },
        history_event={
            "kind": "retire",
            "reason": "replacement_agent_run_canceled",
        },
    )
    if retired is None:
        raise RuntimeError("replacement Run cancellation lost its waiting successor")
    if predecessor is not None:
        predecessor_values: dict[str, Any] = {
            "control_successor_delivery_id": None,
            "control_successor_turn_id": None,
        }
        if predecessor["state"] == "terminal":
            predecessor_values["control_mode"] = None
        elif predecessor.get("control_state") == "pending":
            predecessor_values.update(
                control_state=None,
                control_mode=None,
                control_attempt_id=None,
                control_expected_native_turn_id=None,
                control_receipt_outcome=None,
                control_receipt_json="{}",
            )
        else:
            predecessor_values["control_mode"] = "stop_only"
        unlinked = cas_turn(
            conn,
            str(predecessor["id"]),
            expected_version=int(predecessor["version"]),
            expected_states=(str(predecessor["state"]),),
            values=predecessor_values,
        )
        if unlinked is None:
            raise RuntimeError("replacement Run cancellation lost predecessor unlink")
    return True


def retire_for_archive(conn: Connection, session_id: str) -> dict[str, Any]:
    """Retire only states proven not written; ambiguity remains reconcilable."""

    query = select(message_deliveries).where(
        message_deliveries.c.session_id == session_id, message_deliveries.c.state.in_(RUN_CANCEL_RETIRE_STATES))
    rows = [dict(row) for row in conn.execute(query).mappings()]
    from storage import quota_episode

    quota_episode.clear(conn, session_id)
    retired = 0
    retired_delivery_ids: list[str] = []
    # The leader retires its own members; do not let SQLite's scan order
    # retire a member first and split the group.
    for row in rows:
        if is_quota_row(row) and (turn_carry(row) or {}).get("quota_leader"):
            continue
        if cas_delivery(
            conn,
            str(row["id"]),
            expected_version=int(row["version"]),
            expected_states=(str(row["state"]),),
            values={
                "state": "retired",
                "retired_at": utc_now_iso(),
                "turn_id": None,
                "turn_role": None,
                "turn_position": None,
                "current_attempt_id": None,
                "current_attempt_kind": None,
                "current_target_turn_id": None,
                "current_expected_native_turn_id": None,
                "current_receipt_outcome": None,
                "current_receipt_json": "{}",
                "current_attempt_opened_at": None,
            },
            history_event={"kind": "retire", "reason": "session_archive"},
        ) is not None:
            retired += 1
            retired_delivery_ids.append(str(row["id"]))
    return {
        "retired": retired,
        "delivery_ids": retired_delivery_ids,
    }


def set_draft(conn: Connection, session_id: str, text: str | None, *, quote=None, previous=None, passages=None, letter=None) -> bool:
    # A clear is a real draft revision too: retaining its timestamp prevents an
    # offline client based on the previous revision from recreating text that a
    # successful send already cleared. Microseconds keep rapid edits distinct.
    now = turn_now_iso()
    result = conn.execute(
        update(agent_sessions)
        .where(agent_sessions.c.id == session_id)
        .values(
            composer_draft_text=human_text(text) if text and text.strip() else None,
            composer_draft_updated_at=now,
            updated_at=now,
        )
    )
    if result.rowcount == 1:
        message_quotes.save_draft(conn, session_id, now, quote, previous, passages, letter)
    return result.rowcount == 1


def owns_draft(context) -> bool:
    """A Session has room for one unsent text. Two people would overwrite each other's, so it is the Owner's; everybody
    else's stays in his browser. No context is the Owner at this machine."""
    return context is None or context.owns_instance


def get_draft_state(conn: Connection, session_id: str, context=None) -> dict[str, Any] | None:
    if not owns_draft(context):
        return {"text": "", "updated_at": None}
    row = conn.execute(
        select(
            agent_sessions.c.composer_draft_text,
            agent_sessions.c.composer_draft_updated_at,
        ).where(agent_sessions.c.id == session_id)
    ).first()
    if row is None:
        return None
    return {"text": str(row[0] or ""), "updated_at": row[1], **message_quotes.draft(conn, session_id, row[1], context)}


def get_draft(conn: Connection, session_id: str) -> dict[str, Any] | None:
    state = get_draft_state(conn, session_id)
    if state is None or not (state['text'] or state.get('quote')):
        return None
    return state


def pending_control_for_turn(conn: Connection, turn_id: str) -> dict[str, Any] | None:
    return _one(
        conn,
        select(session_turns)
        .where(session_turns.c.id == turn_id)
        .where(
            session_turns.c.control_state.in_(
                ("pending", "interrupting", "waiting_terminal", "reconciling")
            )
        ),
    )


def turn_has_unresolved_steer(conn: Connection, turn_id: str) -> bool:
    """Whether a steer into the Turn still waits for its receipt to be settled."""
    return (
        conn.execute(
            select(message_deliveries.c.id)
            .where(message_deliveries.c.current_target_turn_id == turn_id)
            .where(message_deliveries.c.state.in_(("steering", "reconciling_steer")))
            .limit(1)
        ).first()
        is not None
    )


def pending_steer_for_turn(conn: Connection, turn_id: str) -> dict[str, Any] | None:
    candidates = select(message_deliveries).where(
        message_deliveries.c.current_target_turn_id == turn_id,
        message_deliveries.c.state == "pending_steer",
    )
    first = _one(conn, candidates.order_by(message_deliveries.c.submitted_at, message_deliveries.c.id).limit(1))
    return first_partner_slot(conn, candidates, first) if first else None


def topic_only(conn, turn_id, *, read=False):
    """``read``: only what the model had in its context. A steer accepted while a
    response is being written opens the Turn for the next one, not for this one."""
    ids = select(message_deliveries.c.id).where(
        message_deliveries.c.turn_id == turn_id, message_deliveries.c.state == 'accepted')
    if read:
        ids = ids.join(messages, messages.c.id == message_deliveries.c.message_id).where(messages.c.context_seq.is_not(None))
    # Callers have established a topic start. Before acceptance, including
    # start failure and recovery, no shared input has opened this Turn.
    # Read to the end: a short-circuited result can pin a WAL snapshot even after pool check-in.
    return all(mid.startswith(TOPIC_INPUT) for mid in conn.scalars(ids).all())


def turn_has_delivery_owner(conn: Connection, turn_id: str) -> bool:
    turn = get_turn(conn, turn_id)
    return bool(turn and get_delivery(conn, str(turn["initial_delivery_id"])))


def deliveries_for_turn(conn: Connection, turn_id: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            select(message_deliveries)
            .where(
                or_(
                    message_deliveries.c.turn_id == turn_id,
                    message_deliveries.c.current_target_turn_id == turn_id,
                )
            )
            .order_by(
                message_deliveries.c.turn_position,
                message_deliveries.c.submitted_at,
                message_deliveries.c.id,
            )
        ).mappings()
    ]


def workspace_notice_source(conn: Connection, metadata: dict[str, Any]) -> tuple[str | None, str | None]:
    """The Session a workspace-addressed failure notice reports on, and its failed Turn.

    A notice in the reserved workspace Session has no Session of its own. Its
    ``failure_id`` names the failed Turn (``turn:<id>``), whose row names the
    Session; a failure without a Turn names only its Run, whose row names the
    Session. Returns ``(session_id, turn_id)``; ``turn_id`` is set only when the
    failure is a Turn of that Session, which is what a retry continues.
    """
    from storage.models import agent_runs, agent_sessions

    if "workspace_creator_session_id" in metadata:
        # Definition failures link to the Session that created the work, not a
        # fresh per-run Session or a failed triage Turn. Never offer Retry here.
        creator = str(metadata["workspace_creator_session_id"] or "").strip()
        if not creator:
            return None, None
        return conn.execute(select(agent_sessions.c.id).where(agent_sessions.c.id == creator)).scalar_one_or_none(), None

    failure_id = str(metadata.get("failure_id") or "")
    if failure_id.startswith("turn:"):
        turn = get_turn(conn, failure_id[len("turn:"):])
        if turn is not None and turn.get("session_id"):
            return str(turn["session_id"]), str(turn["id"])
    run_id = str(metadata.get("run_id") or "").strip()
    if run_id:
        session_id = conn.execute(
            select(agent_runs.c.session_id).where(agent_runs.c.id == run_id)
        ).scalar_one_or_none()
        if session_id:
            return str(session_id), None
    return None, None
