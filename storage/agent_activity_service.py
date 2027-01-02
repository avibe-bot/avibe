"""Turn-grouped agent activity for the Web Chat Activity panel.

Composes persisted activity into per-turn groups:

* interim ``assistant`` messages (``messages`` table, ``type='assistant'``),
* tool steps projected from marked Vibey responses and their canonical results,
  using the same projection as live publication (``storage.tool_activity_service``),
* legacy/backend traces and migrated terminal events from ``agent_events``.
  Transitional traces link to their canonical response/call and deduplicate.

A *turn* ends at its durable Turn row (``session_turns``), the IM
``silent_terminal`` trace, or a terminal row (``error`` / backend-failure
``notify``), or, when a new turn starts without one, is reported as
``interrupted``. A reply (``result``) closes the activity before it, like a
phase boundary, without ending the Turn: a Turn may reply more than once
(``docs/plans/reply-and-turn-end.md``). Durable input roles and start boundaries come from the
Delivery-to-Turn ownership graph: an initial Delivery opens its accepted Turn,
while accepted steer participants remain inside that Turn. Legacy/non-durable
rows fall back to transcript chronology. Message/event rows persist whole-second
``created_at``, but both also mint ids with a MICROSECOND clock prefix
(``<pfx>_<15-hex microsecond epoch><uuid8>``), so the merge sorts by
that decoded microsecond, recovering the true emission order ACROSS tables (a fast
turn's tool call before its same-second terminal; one turn's terminal before the
next turn's same-second opener). Durable Turn terminals retain their own
subsecond timestamp because they do not have a clock-bearing id. A phase
tiebreak (turn-start < activity < terminal) only applies when the microsecond
can't be decoded (format drift), and the whole-second ``created_at`` still
bounds the event scan.

Each group is keyed by the id of its first activity row (stable across summary
and detail reads). ``anchor_message_id`` is the transcript message the chip
renders against: the reply or terminal row that closed it for done/failed
groups, or the next turn's opening message for an interrupted turn (``None`` when the interrupted turn is
the last thing in the session — the chip trails the transcript).

Reads are bounded (recent tail) so a pathological session never triggers an
unbounded scan; the Chat loads the recent transcript first, so the recent turns
are exactly the ones covered.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import and_, bindparam, case, func, or_, select, text

from core.agent_core.hosted_continuations import pending_hosted
from core.agent_core.messages import AssistantMessage, message_from_dict
from core.hosted_activity import native_activities
from core.backend_failure import is_backend_failure_notification
from core.tool_activity import (
    ACTIVITY_FIELDS,
    SOURCE_KEY,
    apply_open_call_start_fallback,
    linked_step,
    object_value,
    project_response_summary,
)
from storage import archive_reads
from storage import agent_events_service, context_visibility, messages_service, tool_activity_service
from storage.agent_session_rows import is_bot_session, may_be_bot_session
from storage.db import try_read_index
from storage.models import agent_events, messages, session_turns
from storage.rooms import TOPIC_INPUT, shown_id
from vibe.message_types import (
    PROMOTED_FROM_KEY,
    PROMOTED_FROM_TYPES,
    activity_role_for,
    is_detached_completion,
    spec_for,
    types_with,
)

# Bound the scan. The Chat retains ~300 recent messages and pages older on
# demand; covering the most-recent MESSAGE_SCAN_LIMIT transcript messages (and
# EVENT_SCAN_LIMIT tool-call events) keeps every recent turn while capping work.
# Groups older than this window are omitted (documented, not silent — see the PR).
MESSAGE_SCAN_LIMIT = 500
EVENT_SCAN_LIMIT = 2000

# Message types that participate in turn structure: visible or hidden turn openers,
# replies, terminals (error/notify/silent-marker), and interim assistant activity rows.
# Hidden lifecycle rows are fetched even though they are not in TRANSCRIPT_TYPES so
# the activity projection preserves the complete Turn boundary.
_CONDITIONAL_TERMINAL_TYPES = types_with("terminalWhenEvents")
_TRANSCRIPT_ACTIVITY_TYPES = tuple(
    message_type
    for message_type in types_with("transcript")
    if spec_for(message_type)["activityRole"] != "none"
    or spec_for(message_type)["terminalWhenEvents"]
    or spec_for(message_type)["detachedCompletion"]
)
_NON_TRANSCRIPT_START_TYPES = tuple(
    message_type
    for message_type in types_with("activityRole")
    if spec_for(message_type)["activityRole"] == "turn_start"
    and message_type not in _TRANSCRIPT_ACTIVITY_TYPES
)
_NON_TRANSCRIPT_TERMINAL_TYPES = tuple(
    message_type
    for message_type in types_with("activityRole")
    if spec_for(message_type)["activityRole"] == "terminal"
    and message_type not in _TRANSCRIPT_ACTIVITY_TYPES
)
_ACTIVITY_TYPES = tuple(
    message_type
    for message_type in types_with("activityRole")
    if spec_for(message_type)["activityRole"] == "activity"
)
_TURN_START_TYPES = frozenset(
    message_type
    for message_type in types_with("activityRole")
    if spec_for(message_type)["activityRole"] == "turn_start"
)
_RELEVANT_MESSAGE_TYPES = (
    *_TRANSCRIPT_ACTIVITY_TYPES,
    *_NON_TRANSCRIPT_START_TYPES,
    *_NON_TRANSCRIPT_TERMINAL_TYPES,
    *_ACTIVITY_TYPES,
)


def _parse_ts(value: Optional[str]) -> datetime:
    """Parse an ISO timestamp from either table into an aware UTC datetime.

    Both tables currently write ``...Z`` (whole seconds); normalize the trailing
    ``Z`` and assume UTC when no offset is present, and tolerate a fractional /
    offset form too (future-proofing). Unparseable values sort first.
    """
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _duration_ms(started_iso: Optional[str], ended_iso: Optional[str]) -> Optional[int]:
    if not started_iso or not ended_iso:
        return None
    delta = (_parse_ts(ended_iso) - _parse_ts(started_iso)).total_seconds() * 1000.0
    if delta < 0:
        return 0
    return int(delta)


def _activity_role(msg_type: Any, metadata: Optional[dict]) -> str:
    """A row's Activity role, where a promoted silent-final result keeps its text's role.

    Only Activity grouping reads the promotion marker: the row stays where its text
    was mid-Turn, so the Turn's groups are the ones that text had. Every other
    reader, fork recovery among them, sees the reply it now is. The marker counts
    only on a ``result`` and only with a type promotion writes, because a client
    may put any metadata on its own message.
    """
    message_type = msg_type if isinstance(msg_type, str) else ""
    values = metadata or {}
    promoted_from = values.get(PROMOTED_FROM_KEY)
    if message_type == "result" and promoted_from in PROMOTED_FROM_TYPES:
        message_type = promoted_from
    return activity_role_for(message_type, values)


def _is_terminal(msg_type: Any, author: Any, metadata: Optional[dict]) -> bool:
    """Whether an agent message legally CLOSES a turn.

    Terminals: a visible ``error`` row or a ``backend_failure`` ``notify`` diagnostic.
    A ``result`` is a reply, not a terminal: the Turn ends at its durable Turn row
    or the invisible ``silent`` event (added to the timeline in ``_timeline``). Only
    cancel/Stop (no terminal at all) stays ``interrupted``.

    A PLAIN ``notify`` is deliberately NOT terminal: agents emit mid-turn notify rows
    that explicitly do not end the turn (e.g. Claude's model-refusal fallback), so
    treating every notify as terminal would split one turn into two groups. A genuine
    notify-only COMPLETION is instead closed by the ``silent`` marker (its turn still
    emits an empty final result at the chokepoint), not by the notify row.
    """
    if author != "agent":
        return False
    return _activity_role(msg_type, metadata) == "terminal"


def _outcome_status(terminal_outcome: Any) -> str:
    """Render a stored terminal outcome as an activity-group status.

    One mapper for both boundary kinds — the durable Turn row and the IM
    ``silent_terminal`` trace that stands in for one — so a settlement never means
    two different things depending on which surface recorded it. A turn that was
    canceled or never written its outcome is ``interrupted``, not ``done``: it
    ended without producing an answer, and the group chip should say so.
    """

    if terminal_outcome == "failed":
        return "failed"
    if terminal_outcome in {"canceled", "not_written"}:
        return "interrupted"
    return "done"


def _terminal_status(msg_type: Any, metadata: Optional[dict] = None) -> str:
    """done for a normal completion (result / silent marker); failed for an ``error``
    or a ``backend_failure`` notify."""
    if msg_type == "error":
        return "failed"
    if (
        msg_type in _CONDITIONAL_TERMINAL_TYPES
        and is_backend_failure_notification(msg_type, metadata)
    ):
        return "failed"
    return "done"


# Fallback tiebreak only (used when a row's microsecond id prefix can't be decoded,
# e.g. format drift): within a single turn the order is open → work → close.
_PHASE_RANK = {
    "turn_start": 0,
    "activity": 1,
    "boundary": 2,
    "detached_completion": 3,
    "terminal": 4,
    "ignore": 5,
}


def _emit_micros(row_id: Optional[str], ts: datetime) -> int:
    """The row's emission microsecond, decoded from the id's clock prefix.

    Both tables mint ids as ``<pfx>_<15-hex microsecond epoch><uuid8>`` (see
    ``messages_service`` / ``agent_events_service``), so this recovers the true
    sub-second emission order ACROSS tables — which whole-second ``created_at``
    cannot. Falls back to the parsed timestamp when an id doesn't match the format.
    """
    row_id = shown_id(row_id or "")
    if len(row_id) >= 19 and row_id[3] == "_":
        try:
            return int(row_id[4:19], 16)
        except ValueError:
            pass
    return int(ts.timestamp() * 1_000_000)


def _event_anchor_micros(event: dict[str, Any], ts: datetime) -> int:
    """The clock that places an event in the scanned window: its own emission, or the row it belongs to.

    A native hosted call is written after the response row that carried it, so it
    names that row (``precedes_message_id``) and belongs wherever that row does.
    """
    metadata = event.get("metadata") or {}
    response_id = event.get("response_id")
    if isinstance(response_id, str) and response_id:
        return _emit_micros(response_id, ts)
    precedes = metadata.get("precedes_message_id")
    if isinstance(precedes, str) and precedes:
        return _emit_micros(precedes, ts)
    legacy_message_id = metadata.get("legacy_message_id")
    return _emit_micros(
        str(legacy_message_id) if legacy_message_id else event.get("id"),
        ts,
    )


def _event_emit_micros(event: dict[str, Any], ts: datetime) -> int:
    """The event's place in the timeline: a hosted call happened before the text of
    its response, so it sorts just ahead of that row."""
    activity = (event.get("content") or {}).get("activity") or {}
    if isinstance(activity, dict) and isinstance(activity.get("order_micros"), int):
        return activity["order_micros"]
    anchor = _event_anchor_micros(event, ts)
    precedes = (event.get("metadata") or {}).get("precedes_message_id")
    return anchor - 1 if isinstance(precedes, str) and precedes else anchor


def _project_native_traces(
    conn, session_id: str, events: list[dict[str, Any]], retained_message_ids: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Read-only repair of released pending cards, using their own committed response.

    Deferred calls still disappear (#2926). A later canonical response in the same
    Turn proves a retry; timestamps, narration and a new user Turn do not. Both
    reads seek bounded retained ids, never scan a Session's growing history.
    """
    candidates = {}
    for event in events:
        card = (event.get("content") or {}).get("hosted")
        if isinstance(card, dict) and card.get("mode") == "native" and card.get("status") == "pending":
            response_id = card.get("response_id") or (event.get("metadata") or {}).get("precedes_message_id")
            if isinstance(response_id, str) and response_id:
                candidates[event["id"]] = (response_id, card.get("call_id"))
    if not candidates:
        return events
    latest: dict[str, int] = {}
    for turn_id, seq in conn.execute(select(
        func.json_extract(messages.c.metadata_json, "$.turn_id"), messages.c.context_seq,
    ).where(
        messages.c.id.in_(retained_message_ids), messages.c.session_id == session_id,
        messages.c.context_seq.is_not(None),
        func.json_extract(messages.c.content_json, "$.model.message.role") == "assistant",
    )):
        if isinstance(turn_id, str) and turn_id:
            latest[turn_id] = max(latest.get(turn_id, -1), seq)
    deferred = set()
    projected = {}
    for row_id, owner_session, raw, metadata, seq in conn.execute(select(
        messages.c.id, messages.c.session_id, messages.c.content_json, messages.c.metadata_json, messages.c.context_seq,
    ).where(messages.c.id.in_({owner for owner, _ in candidates.values()}))):
        if owner_session != session_id:
            continue
        try:
            message = message_from_dict(json.loads(raw or "{}")["model"]["message"])
            turn_id = (json.loads(metadata or "{}") or {}).get("turn_id")
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if isinstance(message, AssistantMessage):
            deferred.update((row_id, call_id) for call_id in pending_hosted(message))
            for activity in native_activities(message, response_id=row_id):
                if activity.status == "pending":
                    fields = {"action": activity.action, "subject": activity.subject, "interruption": activity.interruption}
                    if activity.interruption and isinstance(turn_id, str) and seq is not None and latest.get(turn_id, -1) > seq:
                        fields["retried"] = True
                    projected[row_id, activity.call_id] = fields
    result = []
    for event in events:
        owner = candidates.get(event["id"])
        if owner in deferred:
            continue
        if owner in projected:
            content = event["content"]
            card = {**content["hosted"], **projected[owner]}
            event = {**event, "content": {**content, "hosted": {key: value for key, value in card.items() if value is not None}}}
        result.append(event)
    return result


_EVENT_TAIL_INDEX = "ix_agent_events_session_type_created_id"
_MESSAGE_PK_INDEX = "sqlite_autoindex_messages_1"
# Safety margin subtracted from the window's oldest timestamp when bounding the
# indexed agent_events range scan so same-second truncation or minor clock skew
# between a message and its precedes_message_id / legacy_message_id trace never
# omits an in-window event.
_EVENT_CUTOFF_MARGIN_SECONDS = 60


def _is_utc_iso_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or len(value) < 20:
        return False
    return (value.endswith("Z") or value.endswith("+00:00")) and value[4] == "-" and value[10] == "T"


def _event_window_cutoff(
    oldest_msg_sort: Optional[int],
    min_msg_ts: Optional[datetime],
    all_utc_iso: bool,
) -> Optional[str]:
    """Return a conservative lexical ``created_at >=`` lower bound for UTC ISO windows.

    Using ``YYYY-MM-DDTHH:MM:SS`` (without a trailing ``Z`` or ``+00:00``) sorts
    strictly before every ISO-8601 UTC representation at or after that second.
    Non-ISO or non-UTC test timestamps disable the bound so legacy/synthetic
    rows keep unbounded scan behavior.
    """
    if oldest_msg_sort is None or oldest_msg_sort <= 0 or not all_utc_iso or min_msg_ts is None:
        return None
    try:
        oldest_sort_dt = datetime.fromtimestamp(oldest_msg_sort / 1_000_000, tz=timezone.utc)
        cutoff_dt = min(oldest_sort_dt, min_msg_ts) - timedelta(seconds=_EVENT_CUTOFF_MARGIN_SECONDS)
        return cutoff_dt.strftime("%Y-%m-%dT%H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return None


def _is_response_before_window(response_id: str, oldest_msg_sort: int) -> bool:
    """Whether ``response_id`` carries a decoded clock strictly before ``oldest_msg_sort``."""
    if len(response_id) >= 19 and response_id[3] == "_":
        try:
            return int(response_id[4:19], 16) < oldest_msg_sort
        except ValueError:
            return False
    return False


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if not raw or raw == "{}":
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _accepted_delivery_roles(conn, message_ids: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    accepted_roles: dict[str, dict[str, Any]] = {}
    if not message_ids:
        return accepted_roles
    # This is a retained-message lookup, not a recovery-state lookup. Even
    # with ANALYZE, SQLite can choose recovery_owner(state=?) for a 500-id IN
    # list and walk every accepted Delivery in the database. Pin the keyed
    # seek to the existing 0067 index; the IN predicate implies its partial
    # message_id IS NOT NULL condition. Schema-compatible readers retain it.
    rows = conn.execute(
        text("""
            SELECT message_deliveries.message_id,
                   message_deliveries.id AS delivery_id,
                   message_deliveries.materialized_at,
                   session_turns.id AS turn_id,
                   session_turns.initial_delivery_id,
                   session_turns.started_at,
                   session_turns.created_at AS turn_created_at
            FROM message_deliveries INDEXED BY ix_message_deliveries_message
            JOIN session_turns ON session_turns.id = message_deliveries.turn_id
            WHERE message_deliveries.state = 'accepted'
              AND message_deliveries.message_id IN :message_ids
        """).bindparams(bindparam("message_ids", expanding=True)),
        {"message_ids": message_ids},
    ).mappings()
    for row in rows:
        if row["message_id"] is None:
            continue
        key = str(row["message_id"])
        candidate = dict(row)
        current = accepted_roles.get(key)
        if current is None or candidate["delivery_id"] == candidate["initial_delivery_id"]:
            accepted_roles[key] = candidate
    return accepted_roles


def _classify_message_item(
    *,
    row_id: Any,
    mtype: Any,
    author: Any,
    created_at: Optional[str],
    metadata: dict[str, Any],
    text_value: Any,
    accepted_role: Optional[dict[str, Any]],
    include_text: bool,
    content: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    activity_role = _activity_role(mtype, metadata)
    if mtype == 'assistant' and metadata.get('reply_tool_envelope') is True:
        kind = 'ignore'
    elif _is_terminal(mtype, author, metadata):
        kind = "terminal"
    elif is_detached_completion(
        mtype if isinstance(mtype, str) else "",
        metadata,
    ):
        kind = "detached_completion"
    elif activity_role == "turn_start":
        kind = (
            "turn_start"
            if accepted_role is None
            or accepted_role["delivery_id"]
            == accepted_role["initial_delivery_id"]
            else "ignore"
        )
    elif activity_role == "activity":
        # A row with no text (a response that only called tools, or a hidden silent
        # final) shows nothing; other backends never persist one.
        kind = "activity" if str(text_value or "").strip() else "ignore"
    elif activity_role in {"boundary", "reply"}:
        # A reply closes the activity before it, like a phase boundary; the
        # Turn ends at its durable Turn row or the IM silent marker.
        kind = "boundary"
    else:
        kind = "ignore"
    effective_created_at = created_at
    if kind == "turn_start" and accepted_role is not None:
        effective_created_at = (
            accepted_role.get("started_at")
            or accepted_role.get("materialized_at")
            or accepted_role.get("turn_created_at")
            or effective_created_at
        )
    mts = _parse_ts(effective_created_at)
    return {
        "ts": mts,
        "sort": (
            int(mts.timestamp() * 1_000_000)
            if accepted_role is not None and kind == "turn_start"
            else _emit_micros(row_id, mts)
        ),
        "rank": _PHASE_RANK[kind],
        "created_at": effective_created_at,
        "kind": kind,
        "id": row_id,
        "mtype": mtype,
        "turn_id": str(
            metadata.get("turn_id")
            or (accepted_role or {}).get("turn_id")
            or ""
        ).strip()
        or None,
        "is_transcript": bool(
            spec_for(mtype if isinstance(mtype, str) else "")["transcript"]
        ) and not str(row_id).startswith(TOPIC_INPUT),  # Said in a topic: the main chat has no line to hang steps on.
        "row_kind": "assistant",
        "text": text_value if include_text else None,
        # An intermediate assistant message is rendered through Activity,
        # not ``MessageRow``, so its citation sidecar has to travel with
        # the row or the badge the transcript would draw degrades to the
        # plain domain link here (see ``core.citations``).
        "citations": (
            (content or {}).get("citations") if include_text else None
        ),
        "references": (
            (content or {}).get("references") if include_text else None
        ),
        # The silent marker is a terminal that is INVISIBLE in the transcript,
        # so a group closing on it must anchor to the (visible) turn trigger
        # rather than the marker itself; ``terminal_status`` is resolved here so
        # ``notify`` failure/normal is decided with its metadata in hand.
        "is_silent": False,
        "terminal_status": (
            _terminal_status(mtype, metadata)
            if kind in {"boundary", "detached_completion", "terminal"}
            else None
        ),
    }


# A physical terminal or trace can close or start a group all by itself. Use the
# same ownership proof as guarded SQL, not event timestamps or metadata.turn_id.
_TURN_INPUT = """
    SELECT 1 FROM message_deliveries d JOIN messages m ON m.id = d.message_id
    WHERE d.id = session_turns.initial_delivery_id AND d.state = 'accepted'
      AND d.turn_id = session_turns.id AND d.session_id = session_turns.session_id
      AND m.session_id = d.session_id AND visible_activity(m.session_id, m.id, m.context_seq, m.type)
"""
_VISIBLE_TURN = f"EXISTS ({_TURN_INPUT})"


# Compatibility traces can name a response *outside* the message tail. Check
# every owner before LIMIT and before either reader follows a late alias.
# An unlinked IM boundary needs explicit membership, not chronology.
def _event_link(column: str, path: str) -> str:
    return f"CASE WHEN json_valid(agent_events.{column}) THEN json_extract(agent_events.{column}, '$.{path}') END"


_SOURCE = _event_link("metadata_json", f"{SOURCE_KEY}.response_id")
_PRECEDES = _event_link("metadata_json", "precedes_message_id")
_HOSTED = _event_link("content_json", "hosted.response_id")
_OWNER = f"coalesce({_SOURCE}, {_PRECEDES}, {_HOSTED})"
_TRACE_TURN = f"EXISTS ({_TURN_INPUT} AND activity_trace(agent_events.session_id, agent_events.id, m.id, m.context_seq))"
_VISIBLE_EVENT = f"""
    (agent_events.turn_id IS NULL OR EXISTS (
        SELECT 1 FROM session_turns WHERE session_turns.id = agent_events.turn_id
          AND session_turns.session_id = agent_events.session_id AND {_TRACE_TURN}
    )) AND CASE WHEN {_OWNER} IS NULL THEN CASE WHEN agent_events.turn_id IS NULL
          THEN activity_trace(agent_events.session_id, agent_events.id, NULL, NULL)
          ELSE intact_turn(agent_events.session_id, agent_events.turn_id) END ELSE EXISTS (
        SELECT 1 FROM messages owner WHERE owner.id = {_OWNER}
          AND owner.session_id = agent_events.session_id
          AND owner.id = coalesce({_PRECEDES}, owner.id)
          AND owner.id = coalesce({_HOSTED}, owner.id)
          AND visible_activity(owner.session_id, owner.id, owner.context_seq, owner.type)
          AND activity_trace(agent_events.session_id, agent_events.id, owner.id, owner.context_seq)
    ) END
"""


def snapshot_trace_ids(conn, sid, mask):
    """Unsequenced compatibility events. Store identities, never trace text.

    Carry existing IDs forward even after expiry or an edit: retention may
    remove rows and ownership can narrow, but neither creates a new event.
    """
    saved = mask.trace_ids(sid) if mask else None
    query = select(agent_events.c.id).where(
        agent_events.c.session_id == sid, agent_events.c.event_type.in_(('tool_call', 'silent_terminal')),
    )
    if mask:
        query = query.where(text(_VISIBLE_EVENT))
    return sorted(set(saved or ()).union(conn.scalars(query)))


def _terminal_turn_items(conn, session_id: str, mask) -> list[dict[str, Any]]:
    terminal_items: list[dict[str, Any]] = []
    for turn in conn.execute(
        select(
            session_turns.c.id,
            session_turns.c.terminal_outcome,
            session_turns.c.terminal_at,
        )
        .where(session_turns.c.session_id == session_id)
        .where(session_turns.c.state == "terminal")
        .where(session_turns.c.terminal_outcome != "not_written")
        .where(session_turns.c.terminal_at.is_not(None))
        .where(text(_VISIBLE_TURN) if mask else True)
        # The Session's latest Turns in index order (``ix_session_turns_session_created``):
        # a Session runs its Turns one at a time, so the latest created are the latest
        # ended, and the scan stops at the window instead of sorting the whole history.
        # The timeline is sorted by each terminal's own time below.
        .order_by(
            session_turns.c.created_at.desc(),
            session_turns.c.id.desc(),
        )
        .limit(MESSAGE_SCAN_LIMIT)
    ).mappings():
        terminal_ts = _parse_ts(turn["terminal_at"])
        terminal_items.append(
            {
                "ts": terminal_ts,
                "sort": int(terminal_ts.timestamp() * 1_000_000),
                "rank": _PHASE_RANK["terminal"],
                "created_at": turn["terminal_at"],
                "kind": "terminal",
                "id": f"turn-terminal:{turn['id']}",
                "mtype": "turn_terminal",
                "turn_id": str(turn["id"] or "").strip() or None,
                "row_kind": "turn_terminal",
                "text": None,
                "is_silent": True,
                "terminal_status": _outcome_status(turn["terminal_outcome"]),
            }
        )
    return terminal_items


def _activity_event_rows(
    conn,
    session_id: str,
    *,
    mask,
    limit: int,
    min_created_at: Optional[str],
    detail: bool = False,
) -> list[dict[str, Any]]:
    """The same two indexed event tails for summary and expansion; only expansion needs bodies."""
    cutoff_clause = "AND created_at >= :cutoff" if min_created_at is not None else ""
    if mask:
        cutoff_clause += f" AND ({_VISIBLE_EVENT})"
    params: dict[str, Any] = {"sid": session_id, "limit": limit}
    if min_created_at is not None:
        params["cutoff"] = min_created_at
    columns = "*" if detail else "id, event_type, turn_id, created_at, metadata_json, content_json"
    outer_select = "SELECT * FROM (" if detail else """
        SELECT id, event_type, turn_id, created_at, metadata_json,
               CASE WHEN content_json LIKE '%"activity"%'
                         AND json_valid(content_json) = 1
                         AND json_type(content_json, '$.activity.order_micros') = 'integer'
                    THEN json_extract(content_json, '$.activity.order_micros') END AS order_micros,
               CASE WHEN content_json LIKE '%"activity"%'
                         AND json_valid(content_json) = 1
                         AND json_type(content_json, '$.activity.order_index') = 'integer'
                    THEN json_extract(content_json, '$.activity.order_index') END AS order_index,
               CASE WHEN content_json LIKE '%"hosted"%'
                         AND content_json LIKE '%"pending"%'
                         AND json_valid(content_json) = 1
                         AND json_extract(content_json, '$.hosted.mode') = 'native'
                         AND json_extract(content_json, '$.hosted.status') = 'pending'
                    THEN json_array(
                        json_extract(content_json, '$.hosted.response_id'),
                        json_extract(content_json, '$.hosted.call_id')
                    ) END AS pending_native_json
        FROM (
    """
    hinted_sql = text(f"""
        {outer_select}
            SELECT {columns}
            FROM agent_events INDEXED BY {_EVENT_TAIL_INDEX}
            WHERE session_id = :sid AND event_type = 'tool_call' {cutoff_clause}
            UNION ALL
            SELECT {columns}
            FROM agent_events INDEXED BY {_EVENT_TAIL_INDEX}
            WHERE session_id = :sid AND event_type = 'silent_terminal' {cutoff_clause}
            ORDER BY created_at DESC, id DESC LIMIT :limit
        )
    """)
    with conn.begin_nested():
        with try_read_index(_EVENT_TAIL_INDEX):
            rows = [dict(row) for row in conn.execute(hinted_sql, params).mappings().all()]
            rows.reverse()
            return rows
        fallback = (
            select(
                agent_events.c.id,
                agent_events.c.event_type,
                agent_events.c.turn_id,
                agent_events.c.created_at,
                agent_events.c.metadata_json,
                case(
                    (
                        and_(
                            agent_events.c.content_json.like('%"activity"%'),
                            func.json_valid(agent_events.c.content_json) == 1,
                            func.json_type(agent_events.c.content_json, "$.activity.order_micros") == "integer",
                        ),
                        func.json_extract(agent_events.c.content_json, "$.activity.order_micros"),
                    ),
                    else_=None,
                ).label("order_micros"),
                case(
                    (
                        and_(
                            agent_events.c.content_json.like('%"activity"%'),
                            func.json_valid(agent_events.c.content_json) == 1,
                            func.json_type(agent_events.c.content_json, "$.activity.order_index") == "integer",
                        ),
                        func.json_extract(agent_events.c.content_json, "$.activity.order_index"),
                    ),
                    else_=None,
                ).label("order_index"),
                case(
                    (
                        and_(
                            agent_events.c.content_json.like('%"hosted"%'),
                            agent_events.c.content_json.like('%"pending"%'),
                            func.json_valid(agent_events.c.content_json) == 1,
                            func.json_extract(agent_events.c.content_json, "$.hosted.mode") == "native",
                            func.json_extract(agent_events.c.content_json, "$.hosted.status") == "pending",
                        ),
                        func.json_array(
                            func.json_extract(agent_events.c.content_json, "$.hosted.response_id"),
                            func.json_extract(agent_events.c.content_json, "$.hosted.call_id"),
                        ),
                    ),
                    else_=None,
                ).label("pending_native_json"),
            )
            .where(agent_events.c.session_id == session_id)
            .where(agent_events.c.event_type.in_(("tool_call", "silent_terminal")))
            .order_by(agent_events.c.created_at.desc(), agent_events.c.id.desc())
            .limit(limit)
        )
        if detail:
            fallback = fallback.with_only_columns(agent_events)
        if mask:
            fallback = fallback.where(text(_VISIBLE_EVENT))
        if min_created_at is not None:
            fallback = fallback.where(agent_events.c.created_at >= min_created_at)
        rows = [dict(row) for row in conn.execute(fallback).mappings().all()]
    rows.reverse()
    return rows


def _extra_summary_responses(conn, session_id: str, response_ids: tuple[str, ...]) -> list[dict[str, Any]]:
    """Fetch only linked responses outside the message tail window for summary dedup."""
    hinted_sql = text(f"""
        SELECT id, created_at, context_seq, metadata_json,
               CASE WHEN context_seq IS NOT NULL
                         AND metadata_json LIKE '%"tool_projection"%'
                         AND (content_json LIKE '%"tool_call"%' OR content_json LIKE '%"hosted_tool"%')
                         AND json_valid(metadata_json) = 1
                         AND json_extract(metadata_json, '$.tool_projection.version') = 1
                         AND json_extract(metadata_json, '$.tool_projection.backend') = 'vibey'
                         AND json_valid(content_json) = 1
                    THEN json_extract(content_json, '$.model.message') END AS model_message_json
        FROM messages INDEXED BY {_MESSAGE_PK_INDEX}
        WHERE id IN :ids AND session_id = :session AND context_seq IS NOT NULL
    """).bindparams(bindparam("ids", expanding=True))
    with conn.begin_nested():
        with try_read_index(_MESSAGE_PK_INDEX):
            return [dict(row) for row in conn.execute(hinted_sql, {"ids": response_ids, "session": session_id}).mappings().all()]
        fallback = select(
            messages.c.id,
            messages.c.created_at,
            messages.c.context_seq,
            messages.c.metadata_json,
            case(
                (
                    and_(
                        messages.c.context_seq.is_not(None),
                        messages.c.metadata_json.like('%"tool_projection"%'),
                        or_(
                            messages.c.content_json.like('%"tool_call"%'),
                            messages.c.content_json.like('%"hosted_tool"%'),
                        ),
                        func.json_valid(messages.c.metadata_json) == 1,
                        func.json_extract(messages.c.metadata_json, "$.tool_projection.version") == 1,
                        func.json_extract(messages.c.metadata_json, "$.tool_projection.backend") == "vibey",
                        func.json_valid(messages.c.content_json) == 1,
                    ),
                    func.json_extract(messages.c.content_json, "$.model.message"),
                ),
                else_=None,
            ).label("model_message_json"),
        ).where(
            messages.c.session_id == session_id,
            messages.c.id.in_(response_ids),
            messages.c.context_seq.is_not(None),
        )
        return [dict(row) for row in conn.execute(fallback).mappings().all()]


@context_visibility.masked
def _timeline_summary(conn, session_id: str, topics: bool = False, *, _mask=None) -> list[dict[str, Any]]:
    """Fast, stateless summary timeline for ``list_turn_groups`` (no text/result hydration).

    Produces the exact same group chronology, identities, step counts, anchors,
    and timestamps as ``_timeline(..., include_text=True)`` while projecting only
    the columns and responses inside the retained window.
    """
    effective_limit = min(max(int(MESSAGE_SCAN_LIMIT), 1), 500)

    def summary_columns(messages):
        return select(
            messages.c.id,
            messages.c.type,
            messages.c.author,
            messages.c.created_at,
            messages.c.content_text,
            messages.c.metadata_json,
            messages.c.context_seq,
            case(
                (
                    and_(
                        or_(messages.c.content_text.is_(None), messages.c.content_text == ""),
                        messages.c.type.in_(_ACTIVITY_TYPES),
                        func.json_valid(messages.c.content_json) == 1,
                    ),
                    func.json_extract(messages.c.content_json, "$.text"),
                ),
                else_=None,
            ).label("fallback_text"),
            case(
                (
                    and_(
                        messages.c.context_seq.is_not(None),
                        messages.c.metadata_json.like('%"tool_projection"%'),
                        or_(
                            messages.c.content_json.like('%"tool_call"%'),
                            messages.c.content_json.like('%"hosted_tool"%'),
                        ),
                        func.json_valid(messages.c.metadata_json) == 1,
                        func.json_extract(messages.c.metadata_json, "$.tool_projection.version") == 1,
                        func.json_extract(messages.c.metadata_json, "$.tool_projection.backend") == "vibey",
                        func.json_valid(messages.c.content_json) == 1,
                    ),
                    func.json_extract(messages.c.content_json, "$.model.message"),
                ),
                else_=None,
            ).label("model_message_json"),
        )

    msg_rows = messages_service.activity_rows(
        conn, session_id, _RELEVANT_MESSAGE_TYPES, effective_limit, _mask, summary_columns, topics,
    )
    msg_rows.reverse()

    message_ids = tuple(str(row["id"]) for row in msg_rows if row["id"] is not None)
    turn_start_message_ids = tuple(
        str(row["id"])
        for row in msg_rows
        if row["id"] is not None and row["type"] in _TURN_START_TYPES
    )
    accepted_roles = _accepted_delivery_roles(conn, turn_start_message_ids)

    items: list[dict[str, Any]] = []
    projected_steps: list[dict[str, Any]] = []
    msg_id_set = set(message_ids)
    all_utc_iso = bool(msg_rows)
    min_msg_ts: Optional[datetime] = None

    for row in msg_rows:
        row_id = row["id"]
        metadata = _parse_json_dict(row["metadata_json"])
        if row["model_message_json"] is not None:
            projected_steps.extend(
                project_response_summary(
                    row_id=str(row_id),
                    created_at=row["created_at"],
                    context_seq=row["context_seq"],
                    metadata=metadata,
                    model_message_raw=row["model_message_json"],
                )
            )
        if all_utc_iso and not _is_utc_iso_timestamp(row["created_at"]):
            all_utc_iso = False
        accepted_role = accepted_roles.get(str(row_id or ""))
        item = _classify_message_item(
            row_id=row_id,
            mtype=row["type"],
            author=row["author"],
            created_at=row["created_at"],
            metadata=metadata,
            text_value=row["content_text"] or row["fallback_text"] or "",
            accepted_role=accepted_role,
            include_text=False,
        )
        if all_utc_iso and not _is_utc_iso_timestamp(item["created_at"]):
            all_utc_iso = False
        if min_msg_ts is None or item["ts"] < min_msg_ts:
            min_msg_ts = item["ts"]
        items.append(item)

    oldest_msg_sort = min((item["sort"] for item in items), default=None)
    events_cutoff = _event_window_cutoff(oldest_msg_sort, min_msg_ts, all_utc_iso)
    ev_rows = _activity_event_rows(
        conn,
        session_id,
        mask=_mask,
        limit=EVENT_SCAN_LIMIT,
        min_created_at=events_cutoff,
    )

    pending_candidates: dict[str, tuple[str, Any]] = {}
    in_window_events: list[tuple[dict[str, Any], dict[str, Any], datetime, int]] = []
    candidate_extra_links: list[tuple[str, str]] = []

    for ev in ev_rows:
        ev_meta = _parse_json_dict(ev["metadata_json"])
        ets = _parse_ts(ev["created_at"])
        precedes = ev_meta.get("precedes_message_id")
        if isinstance(precedes, str) and precedes:
            anchor = _emit_micros(precedes, ets)
        else:
            legacy_mid = ev_meta.get("legacy_message_id")
            anchor = _emit_micros(str(legacy_mid) if legacy_mid else ev["id"], ets)

        in_window = oldest_msg_sort is None or anchor >= oldest_msg_sort
        if ev["pending_native_json"] is not None and in_window:
            try:
                p_resp, p_call = json.loads(ev["pending_native_json"])
            except (TypeError, ValueError):
                p_resp, p_call = None, None
            resp_id = p_resp or precedes
            if isinstance(resp_id, str) and resp_id:
                pending_candidates[ev["id"]] = (resp_id, p_call)

        if linked_step(ev_meta) is not None:
            rid = ev_meta[SOURCE_KEY]["response_id"]
            if rid not in msg_id_set and (
                in_window
                or oldest_msg_sort is None
                or not _is_response_before_window(rid, oldest_msg_sort)
            ):
                candidate_extra_links.append((ev["id"], rid))

        if in_window:
            in_window_events.append((ev, ev_meta, ets, anchor))

    deferred_native: set[tuple[str, Any]] = set()
    if pending_candidates:
        owner_ids = {owner for owner, _ in pending_candidates.values()}
        for row_id, owner_session, raw in conn.execute(
            select(messages.c.id, messages.c.session_id, messages.c.content_json)
            .where(messages.c.id.in_(owner_ids))
        ):
            if owner_session != session_id:
                continue
            try:
                message = message_from_dict(json.loads(raw or "{}")["model"]["message"])
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if isinstance(message, AssistantMessage):
                deferred_native.update((row_id, call_id) for call_id in pending_hosted(message))

    extra_response_ids = {
        rid
        for ev_id, rid in candidate_extra_links
        if pending_candidates.get(ev_id) not in deferred_native
    }
    if extra_response_ids:
        for erow in _extra_summary_responses(conn, session_id, tuple(extra_response_ids)):
            if erow["model_message_json"] is None:
                continue
            projected_steps.extend(
                project_response_summary(
                    row_id=str(erow["id"]),
                    created_at=erow["created_at"],
                    context_seq=erow["context_seq"],
                    metadata=object_value(erow["metadata_json"]),
                    model_message_raw=erow["model_message_json"],
                )
            )

    projected_ids = {step["id"] for step in projected_steps}
    own = tool_activity_service.own_words(conn, session_id, projected_steps)
    projected_steps = [step for step in projected_steps if step["id"] not in own]

    for ev, ev_meta, ets, anchor in in_window_events:
        if pending_candidates.get(ev["id"]) in deferred_native:
            continue
        if linked_step(ev_meta) in projected_ids:
            continue
        if isinstance(ev["order_micros"], int):
            event_sort = ev["order_micros"]
        else:
            precedes = ev_meta.get("precedes_message_id")
            event_sort = anchor - 1 if isinstance(precedes, str) and precedes else anchor

        if ev["event_type"] == "silent_terminal":
            items.append(
                {
                    "ts": ets,
                    "sort": event_sort,
                    "rank": _PHASE_RANK["terminal"],
                    "created_at": ev["created_at"],
                    "kind": "terminal",
                    "id": ev["id"],
                    "mtype": "silent_terminal",
                    "turn_id": str(ev["turn_id"] or "").strip() or None,
                    "row_kind": "turn_terminal",
                    "text": None,
                    "is_silent": True,
                    "terminal_status": _outcome_status(ev_meta.get("terminal_outcome")),
                }
            )
            continue

        item: dict[str, Any] = {
            "ts": ets,
            "sort": event_sort,
            "rank": _PHASE_RANK["activity"],
            "created_at": ev["created_at"],
            "kind": "activity",
            "id": ev["id"],
            "mtype": "tool_call",
            "turn_id": str(ev["turn_id"] or "").strip() or None,
            "row_kind": "tool_call",
            "text": None,
            "hosted": None,
        }
        if ev["order_index"] is not None:
            item["order_index"] = ev["order_index"]
        items.append(item)

    for step in projected_steps:
        ets = _parse_ts(step["created_at"])
        if oldest_msg_sort is not None and _emit_micros(step["response_id"], ets) < oldest_msg_sort:
            continue
        items.append(
            {
                "ts": ets,
                "sort": step["order_micros"],
                "rank": _PHASE_RANK["activity"],
                "created_at": step["created_at"],
                "kind": "activity",
                "id": step["id"],
                "mtype": "tool_call",
                "turn_id": str(step["turn_id"] or "").strip() or None,
                "row_kind": "tool_call",
                "text": None,
                "hosted": None,
                "order_index": step["order_index"],
            }
        )

    items.extend(_terminal_turn_items(conn, session_id, _mask))
    items.sort(key=lambda item: (item["sort"], item["rank"], item.get("order_index", 0), item["id"]))
    return items


def _timeline(
    conn,
    session_id: str,
    *,
    include_text: bool,
    authorization_context: Any = None,
    topics: bool = False,
) -> list[dict[str, Any]]:
    """Merge the recent tail of relevant messages + tool-call events into one
    chronologically-ordered list of classified items, projecting marked canonical
    tool calls and retaining legacy/non-Vibey trace readers."""
    if not include_text and authorization_context is None:
        return _timeline_summary(conn, session_id, topics)
    return _timeline_detail(conn, session_id, include_text=include_text, authorization_context=authorization_context, topics=topics)


@context_visibility.masked
def _timeline_detail(conn, session_id: str, *, include_text, authorization_context, topics, _mask=None) -> list[dict[str, Any]]:
    msgs = messages_service.activity_tail(
        conn, session_id, _RELEVANT_MESSAGE_TYPES, MESSAGE_SCAN_LIMIT, authorization_context, _mask, topics,
    )
    message_ids = tuple(
        str(message["id"])
        for message in msgs
        if message.get("id") is not None
    )
    turn_start_message_ids = tuple(
        str(message["id"])
        for message in msgs
        if message.get("id") is not None and message.get("type") in _TURN_START_TYPES
    )
    accepted_roles = _accepted_delivery_roles(conn, turn_start_message_ids)

    items: list[dict[str, Any]] = []
    for msg in msgs:
        items.append(
            _classify_message_item(
                row_id=msg.get("id"),
                mtype=msg.get("type"),
                author=msg.get("author"),
                created_at=msg.get("created_at"),
                metadata=msg.get("metadata") or {},
                text_value=msg.get("text"),
                accepted_role=accepted_roles.get(str(msg.get("id") or "")),
                include_text=include_text,
                content=msg.get("content"),
            )
        )

    # Bound events to the scanned message window: in a long session the 500-message
    # tail can start after some of the fetched events, and an event whose turn
    # boundary was NOT fetched would otherwise be grouped as pending and anchored to
    # the first visible turn — surfacing an earlier turn's tool calls above the wrong
    # message. Compare by the decoded microsecond sort key (not just the whole
    # second), so a same-second event emitted BEFORE the oldest scanned message is
    # dropped too.
    oldest_msg_sort = min((item["sort"] for item in items), default=None)

    # Use the same coarse cutoff as the summary on returned branches. It
    # bounds the two indexed seeks even when all recent traces were discarded.
    cutoff = None
    if _mask:
        cutoff = _event_window_cutoff(
            oldest_msg_sort,
            min((item["ts"] for item in items), default=None),
            all(_is_utc_iso_timestamp(row.get("created_at")) for row in (*msgs, *items)),
        )
    events = [
        agent_events_service._row_to_payload(conn, row)
        for row in _activity_event_rows(
            conn, session_id, mask=_mask, limit=EVENT_SCAN_LIMIT, min_created_at=cutoff, detail=True,
        )
    ]
    events = _project_native_traces(conn, session_id, events, message_ids)
    projection_ids = set(message_ids)
    # Validate bounded transitional aliases even when their source just fell out
    # of the message window. Otherwise a late physical trace would reappear with
    # an evt_ identity here and disappear again when that redundant row expires.
    # Skip aliases whose trace and response both lie strictly before the window.
    for event in events:
        if linked_step(event.get("metadata")) is None:
            continue
        rid = event["metadata"][SOURCE_KEY]["response_id"]
        if rid in projection_ids:
            continue
        event_ts = _parse_ts(event.get("created_at"))
        if (
            oldest_msg_sort is None
            or _event_anchor_micros(event, event_ts) >= oldest_msg_sort
            or not _is_response_before_window(rid, oldest_msg_sort)
        ):
            projection_ids.add(rid)
    events = tool_activity_service.merge_steps(events, tool_activity_service.response_steps(
        conn, session_id=session_id, response_ids=projection_ids,
    ))
    for event in events:
        facts = (event.get("content") or {}).get("activity")
        facts = facts if isinstance(facts, dict) else {}
        event_ts = _parse_ts(event.get("created_at"))
        event_sort = _event_emit_micros(event, event_ts)
        # Window membership by the row the event belongs to, never by its sort key:
        # a card sorted just ahead of the oldest retained response is still its card.
        if oldest_msg_sort is not None and _event_anchor_micros(event, event_ts) < oldest_msg_sort:
            continue
        if event.get("event_type") == "silent_terminal":
            terminal_outcome = (event.get("metadata") or {}).get(
                "terminal_outcome"
            )
            items.append(
                {
                    "ts": event_ts,
                    "sort": event_sort,
                    "rank": _PHASE_RANK["terminal"],
                    "created_at": event.get("created_at"),
                    "kind": "terminal",
                    "id": event.get("id"),
                    "mtype": "silent_terminal",
                    "turn_id": str(event.get("turn_id") or "").strip() or None,
                    "row_kind": "turn_terminal",
                    "text": None,
                    "is_silent": True,
                    # Same mapping as the durable-Turn branch below, because the
                    # silent marker IS the IM stand-in for one: a turn the service
                    # retired writes ``canceled`` here too, and rendering that as a
                    # green ``done`` would claim an answer that was never produced.
                    "terminal_status": _outcome_status(terminal_outcome),
                }
            )
            continue
        items.append(
            {
                "ts": event_ts,
                "sort": event_sort,
                "rank": _PHASE_RANK["activity"],
                "created_at": event.get("created_at"),
                "kind": "activity",
                "id": event.get("id"),
                "mtype": "tool_call",
                "turn_id": str(event.get("turn_id") or "").strip() or None,
                "row_kind": "tool_call",
                "text": event.get("text") if include_text else None,
                # A hosted-tool call carries its card (``core.hosted_activity``); every
                # other tool call is its text alone.
                "hosted": ((event.get("content") or {}).get("hosted") if include_text else None),
                **{key: value for key, value in facts.items() if key in ACTIVITY_FIELDS},
            }
        )
    items.extend(_terminal_turn_items(conn, session_id, _mask))
    # Canonical steps supply their response anchor and block order explicitly;
    # legacy rows retain decoded emission order. Rank only breaks phase ties.
    items.sort(key=lambda item: (item["sort"], item["rank"], item.get("order_index", 0), item["id"]))
    return items


def _make_group(
    pending: list[dict[str, Any]],
    *,
    status: str,
    anchor_id: Optional[str],
    anchor_position: str,
    open_turn: bool,
    started_iso: Optional[str],
    ended_iso: Optional[str],
    include_rows: bool,
    turn_id: Optional[str],
) -> dict[str, Any]:
    started = started_iso or pending[0]["created_at"]
    group: dict[str, Any] = {
        "id": pending[0]["id"],
        # A group is positioned relative to a transcript message that is AT OR BEFORE
        # the group's own end (never a future message): done/failed anchor to their
        # reply or terminal row (rendered BEFORE it — hug it from above); interrupted
        # anchor to the turn's trigger / the boundary before its activity (rendered
        # AFTER it). ``open_turn`` marks the last un-terminated turn — the only group
        # the frontend may promote into the tail live card while it is still running.
        "anchor_message_id": anchor_id,
        "anchor_position": anchor_position,
        "open": open_turn,
        "status": status,
        "steps": len(pending),
        "started_at": started,
        "ended_at": ended_iso,
        "duration_ms": _duration_ms(started, ended_iso),
        "_turn_id": turn_id,
    }
    if include_rows:
        group["rows"] = [
            apply_open_call_start_fallback(
                {
                    "id": item["id"],
                    "kind": item["row_kind"],
                    "text": item.get("text") or "",
                    "created_at": item["created_at"],
                    # Migrated event ids are hashes; only storage has the original clock.
                    "order_micros": item["sort"],
                    **{key: item[key] for key in ACTIVITY_FIELDS if key in item},
                    # Omitted entirely when there is nothing to carry, so an ordinary
                    # row keeps the wire shape it always had.
                    **(
                        {"citations": item["citations"]}
                        if isinstance(item.get("citations"), list) and item["citations"]
                        else {}
                    ),
                    **(
                        {"references": item["references"]}
                        if isinstance(item.get("references"), list) and item["references"]
                        else {}
                    ),
                    **({"hosted": item["hosted"]} if isinstance(item.get("hosted"), dict) else {}),
                },
                open_turn=open_turn and bool(item.get("turn_id")),
            )
            for item in pending
        ]
    return group


def _build_groups(items: list[dict[str, Any]], *, include_rows: bool) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    turn_start_iso: Optional[str] = None
    turn_id: Optional[str] = None
    # Id of the most recent transcript-visible boundary (turn_start OR terminal). An
    # interrupted turn anchors BACKWARD to this — the boundary immediately before its
    # activity (its trigger) — so its chip is positioned by its OWN chronology and
    # never attaches to a future message (the ordering bug).
    last_boundary_id: Optional[str] = None
    for item in items:
        kind = item["kind"]
        if kind == "activity":
            if turn_id is None:
                turn_id = item.get("turn_id")
            pending.append(item)
        elif kind == "turn_start":
            if pending:
                # Activity with no terminal before a new turn opened → interrupted;
                # anchor AFTER the boundary that preceded this activity (its trigger),
                # NOT the next turn's opener. Not ``open`` — a later turn exists.
                groups.append(
                    _make_group(
                        pending,
                        status="interrupted",
                        anchor_id=last_boundary_id,
                        anchor_position="after",
                        open_turn=False,
                        started_iso=turn_start_iso,
                        ended_iso=pending[-1]["created_at"],
                        include_rows=include_rows,
                        turn_id=turn_id,
                    )
                )
                pending = []
            turn_start_iso = item["created_at"]
            turn_id = item.get("turn_id")
            if item["is_transcript"]:
                last_boundary_id = item["id"]
        elif kind == "boundary":
            if pending:
                groups.append(
                    _make_group(
                        pending,
                        status=item["terminal_status"],
                        anchor_id=item["id"],
                        anchor_position="before",
                        open_turn=False,
                        started_iso=turn_start_iso,
                        ended_iso=item["created_at"],
                        include_rows=include_rows,
                        turn_id=turn_id,
                    )
                )
                pending = []
            # This output completes the preceding visible work without ending the
            # logical Turn. Later activity belongs after this boundary and times
            # from it until the eventual terminal or interruption.
            turn_start_iso = item["created_at"]
            if item["is_transcript"]:
                last_boundary_id = item["id"]
        elif kind == "detached_completion":
            owner_turn_id = item.get("turn_id")
            pending_turn_ids = {
                pending_item.get("turn_id")
                for pending_item in pending
                if pending_item.get("turn_id")
            }
            has_unresolved_origin = any(
                group["status"] == "interrupted" for group in groups
            )
            provenance_matches_pending = bool(
                owner_turn_id
                and (
                    (
                        owner_turn_id == turn_id
                        and pending_turn_ids <= {owner_turn_id}
                    )
                    or (turn_id is None and pending_turn_ids == {owner_turn_id})
                )
            )
            owns_pending = bool(
                provenance_matches_pending
                # Recovered legacy activity may have no provenance on either side.
                # Only the sole unresolved group is safe to close chronologically.
                or (
                    owner_turn_id is None
                    and turn_id is None
                    and not pending_turn_ids
                    and not has_unresolved_origin
                )
            )
            if pending and owns_pending:
                groups.append(
                    _make_group(
                        pending,
                        status=item["terminal_status"],
                        anchor_id=item["id"],
                        anchor_position="before",
                        open_turn=False,
                        started_iso=turn_start_iso,
                        ended_iso=item["created_at"],
                        include_rows=include_rows,
                        turn_id=owner_turn_id,
                    )
                )
                pending = []
                turn_start_iso = None
                turn_id = None
            elif owner_turn_id:
                # A later Turn may already have interrupted the origin group. Repair
                # that group by provenance without consuming the newer Turn's rows.
                for group in reversed(groups):
                    if (
                        group.get("_turn_id") == owner_turn_id
                        and group["status"] == "interrupted"
                    ):
                        group.update(
                            status=item["terminal_status"],
                            anchor_message_id=item["id"],
                            anchor_position="before",
                            open=False,
                            ended_at=item["created_at"],
                            duration_ms=_duration_ms(
                                group.get("started_at"),
                                item["created_at"],
                            ),
                        )
                        break
        elif kind == "terminal":
            if pending:
                # A silent marker is invisible in the transcript, so its DONE group
                # anchors to the (visible) turn trigger AFTER it — never to the marker,
                # which the frontend can't position against (#935 backward-anchor). A
                # visible terminal (error/notify) anchors to itself, BEFORE it
                # (the chip hugs the reply from above).
                if item["is_silent"]:
                    anchor_id, anchor_position = last_boundary_id, "after"
                else:
                    anchor_id, anchor_position = item["id"], "before"
                groups.append(
                    _make_group(
                        pending,
                        status=item["terminal_status"],
                        anchor_id=anchor_id,
                        anchor_position=anchor_position,
                        open_turn=False,
                        started_iso=turn_start_iso,
                        ended_iso=item["created_at"],
                        include_rows=include_rows,
                        turn_id=turn_id,
                    )
                )
                pending = []
            turn_start_iso = None
            turn_id = None
            # Keep ``last_boundary_id`` on a TRANSCRIPT-VISIBLE row: a visible terminal
            # becomes the new boundary; the invisible silent marker does NOT (a later
            # turn must still anchor to a row the frontend can render).
            if not item["is_silent"]:
                last_boundary_id = item["id"]
        # kind == "ignore": leave pending + boundary + turn_start untouched
    if pending:
        # The last un-terminated turn. Anchor AFTER its trigger (never the tail); the
        # frontend renders it as an interrupted chip there, OR — while the turn is
        # still running — promotes it into the tail live card (``open``).
        groups.append(
            _make_group(
                pending,
                status="interrupted",
                anchor_id=last_boundary_id,
                anchor_position="after",
                open_turn=True,
                started_iso=turn_start_iso,
                ended_iso=pending[-1]["created_at"],
                include_rows=include_rows,
                turn_id=turn_id,
            )
        )
    for group in groups:
        group.pop("_turn_id", None)
    return groups


@archive_reads.session
def list_turn_groups(conn, *, session_id: str, authorization_context: Any = None) -> dict[str, Any]:
    """Summary of every activity group in the recent window: one entry per turn
    that produced ≥1 activity row, without the (potentially large) row text."""
    from storage.project_access_service import manages

    topics = manages(authorization_context)
    items = _timeline(conn, session_id, include_text=False, topics=topics)
    groups = _build_groups(items, include_rows=False)
    loose = [group for group in groups if group["anchor_message_id"] is None]
    if topics and loose and may_be_bot_session(conn.engine, session_id):
        # What topics began can fill the window alone. It follows the last words said here, however long ago.
        shown = next((item["id"] for item in items if item.get("is_transcript")), None)
        last: list[dict[str, Any]] = []
        if not shown:
            with context_visibility.scope(conn, session_id) as mask:
                last = messages_service.activity_rows(
                    conn, session_id, messages_service.TRANSCRIPT_TYPES, 1, mask,
                    projection=lambda table: select(table.c.id), topics=False,
                )
        for group in loose:
            group.update(anchor_message_id=shown or (last[0]["id"] if last else None), anchor_position="before" if shown else "after")
    return {"groups": groups}


@archive_reads.session
def private_steps(conn, session_id, context, turn_ids):
    """A marked partner's tool text belongs to the room owner, live and on expand.

    For a chat that was once a partner and returned to an ordinary Project, turns marked
    ``partner_private`` at removal stay hidden from Viewers independently of current Bot state.
    """
    from storage.project_access_service import manages

    if manages(context):
        return False
    ids = {tid for tid in turn_ids if isinstance(tid, str) and tid}
    if not ids:
        return False
    t = session_turns.c
    valid_evidence = case((func.json_valid(t.terminal_evidence_json) == 1, t.terminal_evidence_json), else_="{}")
    if is_bot_session(conn, session_id):
        predicate = func.json_type(valid_evidence, "$.speaks_by_send") == "true"
    else:
        predicate = func.json_type(valid_evidence, "$.partner_private") == "true"
    return conn.scalar(select(t.id).where(t.id.in_(ids), t.session_id == session_id, predicate).limit(1)) is not None


@archive_reads.session
def get_turn_group(
    conn,
    *,
    session_id: str,
    group_id: str,
    authorization_context: Any = None,
) -> Optional[dict[str, Any]]:
    """One group's full rows (interim assistant text + tool-call text), for the
    lazy expand. ``group_id`` is the group's first-activity-row id (from the
    summary). Returns ``None`` when no group matches."""
    from storage.project_access_service import manages

    items = _timeline(conn, session_id, include_text=True, authorization_context=authorization_context,
                      topics=manages(authorization_context))
    for group in _build_groups(items, include_rows=True):
        if group['id'] == group_id:
            # A retained window may start mid-Turn. Check the actual step origins,
            # not a currently active Turn or whichever message anchors the group.
            ids = {row['id'] for row in group['rows']}
            origins = (item.get('turn_id') for item in items if item['id'] in ids)
            if private_steps(conn, session_id, authorization_context, origins):
                group['rows'] = []
            return group
    return None
