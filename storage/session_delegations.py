"""The latest accepted Harness exchange for each directed pair of Sessions.

This is a projection, not reply attribution: any Agent message answers the reverse
pair. Runtime reports answer a pair without asking for a report in return.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import bindparam, case, exists, func, literal_column, or_, select, text, update

from core.read_attribution import track_read_op
from storage.db import try_read_index
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.delivery_states import DELIVERY_STATE_MATRIX
from storage.models import (
    agent_runs,
    agent_sessions,
    message_deliveries,
    session_delegations,
    session_turns,
)

IDLE_NOTICE_ACTOR_PREFIX = "delegation-idle:"
#: ``session_turns.terminal_evidence_json`` key this version writes on every Turn end
#: (``message_deliveries.terminalize_turn``). A dispatched Turn whose end lacks it was
#: ended by an older version: history, never answered with a receipt. 3.2.8rc2 sent
#: 24 receipts for dispatches up to ten days old on its first scan.
RECEIPT_ELIGIBLE_EVIDENCE_KEY = "delegation_receipt_eligible"
_PENDING_DELIVERIES = tuple(state for state, policy in DELIVERY_STATE_MATRIX.items() if policy.ordering != "terminal")
_LIVE_RUN_STATUSES = ("queued", "pending", "running", "processing")
_CANCELED_RUN_STATUSES = ("canceled", "cancelled")


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


def _canceled_delivery_query(run_id: str):
    return select(message_deliveries.c.delivery_history_json).select_from(
        agent_runs.join(message_deliveries, message_deliveries.c.id == agent_runs.c.delivery_id)
    ).where(
        agent_runs.c.id == run_id, agent_runs.c.status.in_(_CANCELED_RUN_STATUSES),
        message_deliveries.c.session_id == agent_runs.c.session_id,
        message_deliveries.c.state == "retired", message_deliveries.c.turn_id.is_(None),
    )


def _canceled_carry(conn: Connection, run_id: str) -> bool:
    """A retired carry never reached a successor Turn. Quota Stop owns its own returns."""
    from storage.message_deliveries import turn_carry

    delivery = conn.execute(_canceled_delivery_query(run_id)).mappings().first()
    carry = turn_carry(dict(delivery)) if delivery else None
    return bool(carry and carry.get("source_turn_id") and not carry.get("quota_wait"))


def record_accepted_exchange(conn: Connection, *, message_id: str, snapshot: dict[str, Any], at: str) -> None:
    """Called once, in the transaction inserting an accepted Harness Message.

    Merged/P1 inputs keep each Run's provenance. Read the Run itself rather than
    trusting text or display labels; user/Watch/Task/Vault messages never delegate.
    """
    if snapshot.get("source") != "harness":
        return
    metadata = _object(snapshot.get("metadata_json"))
    if metadata.get("turn_carry"):
        # A failed or stopped Turn carried this input on (#4010): continued processing
        # of an input already accepted once, neither a new send nor a return. The pair
        # projection already counted it; leave both directions as they stand.
        return
    sources = metadata.get("merged_harness_sources")
    if not isinstance(sources, list):
        sources = [_object(metadata.get("scheduled_provenance")).get("platform_specific")]
    recipient = str(snapshot["session_id"])
    for source in sources:
        if not isinstance(source, dict) or source.get("task_trigger_kind") != "agent_run":
            continue
        run = conn.execute(select(
            agent_runs.c.id, agent_runs.c.run_type, agent_runs.c.session_id,
            agent_runs.c.source_kind, agent_runs.c.source_actor, agent_runs.c.metadata_json, agent_runs.c.parent_run_id,
        ).where(agent_runs.c.id == source.get("task_execution_id"))).mappings().first()
        if run is None or run["run_type"] != "agent_run" or run["session_id"] != recipient:
            continue
        if run["source_kind"] == "agent":
            sender = run["source_actor"]
        elif run["source_kind"] == "callback":
            sender = _object(run["metadata_json"]).get("source_session_id")
        else:
            continue
        if not isinstance(sender, str) or sender == recipient or not conn.execute(
            select(agent_sessions.c.id).where(agent_sessions.c.id == sender)
        ).scalar_one_or_none():
            continue
        reverse = update(session_delegations).where(
            session_delegations.c.sender_session_id == recipient,
            session_delegations.c.recipient_session_id == sender,
            session_delegations.c.state.in_(("open", "notified", "answered")),
        )
        actor = str(run["source_actor"] or "")
        if run["source_kind"] == "callback" and actor.startswith(IDLE_NOTICE_ACTOR_PREFIX):
            # A receipt answers only the dispatch it was sent for, not a newer one (#4014 review).
            reverse = reverse.where(session_delegations.c.run_id == actor[len(IDLE_NOTICE_ACTOR_PREFIX):])
        elif run["source_kind"] == "callback" and (parent := run["parent_run_id"]):
            from storage.message_deliveries import AGENT_RUN_FAILURE_NOTICE_ACTOR_MARKER

            # A delayed cancellation notice is about this Run, not the next dispatch.
            if actor == f"{parent}{AGENT_RUN_FAILURE_NOTICE_ACTOR_MARKER}canceled" and _canceled_carry(conn, parent):
                reverse = reverse.where(session_delegations.c.run_id == parent)
        answered = conn.execute(reverse.values(state="answered", updated_at=at)).rowcount
        if _object(run["metadata_json"]).get("no_reply") is True:
            # The run is still delivered and traceable, but it is informational:
            # it answers an existing reverse delegation without opening another.
            continue
        # Once B answers A, further progress/final/supplemental messages stay
        # answers. Only A sending again rearms A→B; wording/turns are not judged.
        if run["source_kind"] != "agent" or answered:
            continue

        values = dict(
            sender_session_id=sender, recipient_session_id=recipient,
            message_id=message_id, run_id=run["id"], state="open", notice_run_id=None, updated_at=at,
        )
        conn.execute(insert(session_delegations).values(**values).on_conflict_do_update(
            index_elements=[session_delegations.c.sender_session_id, session_delegations.c.recipient_session_id],
            set_={key: value for key, value in values.items() if key not in {"sender_session_id", "recipient_session_id"}},
        ))


def has_dispatch_pair(conn: Connection, sender_session_id: str, recipient_session_id: str) -> bool:
    """Whether this accepted dispatch direction has existed, including closed pairs.

    For an incoming B→A message, probe (A, B) to recognize A's own delegate.
    Queued/unaccepted sends and ordinary reverse answers do not create a pair.
    """
    return _has_rows(conn, select(session_delegations.c.sender_session_id).where(
        session_delegations.c.sender_session_id == sender_session_id,
        session_delegations.c.recipient_session_id == recipient_session_id,
    ))


def candidate_query(*, limit: int, cursor: str | None = None, occupied: frozenset[str] = frozenset()):
    """Page only pending pairs, never the Run/Message history."""
    query = (
        select(session_delegations, agent_runs.c.metadata_json.label("dispatch_metadata"),
               agent_runs.c.status.label("dispatch_status"), message_deliveries.c.state.label("delivery_state"),
               session_turns.c.state.label("dispatch_state"))
        .select_from(session_delegations.outerjoin(agent_runs, agent_runs.c.id == session_delegations.c.run_id)
                     .outerjoin(message_deliveries, message_deliveries.c.id == agent_runs.c.delivery_id)
                     .outerjoin(session_turns, session_turns.c.id == message_deliveries.c.turn_id))
        .where(session_delegations.c.state == "open")
    )
    if cursor:
        query = query.where(session_delegations.c.run_id > cursor)
    if occupied:
        query = query.where(~session_delegations.c.run_id.in_(occupied))
    return query.order_by(session_delegations.c.run_id).limit(limit)


def dispatch_still_busy(row) -> bool:
    # Let the writer verify a canceled carry even without a Turn to end.
    if row["dispatch_status"] in _CANCELED_RUN_STATUSES and row["delivery_state"] == "retired":
        return False
    # The rollback-only no_reply pair is retired even before the Turn ends.
    return row["dispatch_state"] != "terminal" and _object(row["dispatch_metadata"]).get("no_reply") is not True


def _has_rows(conn: Connection, query) -> bool:
    return bool(conn.execute(select(exists(query))).scalar())


def pending_wake_queries(session_id: str):
    """Session-keyed probes for work the recipient is still doing or about to do.

    Only a live or waiting Turn, queued input, a live Run for it, or a report it
    is sending count. A Watch or Task it armed, or a delegation of its own still
    open, does not: each can wait for hours, and the dispatcher would hear nothing
    meanwhile (11-15 stall retro). The receipt says the dispatched Turn ended, which
    is true however the recipient arranged to continue.
    """
    return (
        select(session_turns.c.id).where(
            session_turns.c.session_id == session_id, text("state in ('starting', 'active')"),
        ),
        select(session_turns.c.id).where(
            session_turns.c.session_id == session_id, text("state = 'waiting'"),
        ),
        select(message_deliveries.c.id).where(
            message_deliveries.c.session_id == session_id, message_deliveries.c.state.in_(_PENDING_DELIVERIES),
        ),
        select(agent_runs.c.id).where(
            agent_runs.c.session_id == session_id, agent_runs.c.status.in_(_LIVE_RUN_STATUSES),
        ),
    )


def pending_return_queries(sender: str, recipient: str, run_id: str | None = None):
    """A return B→A still on its way defers the notice, not just the latest Run's callback.

    "On its way" means not yet accepted by A: once A accepted it, A has it, and A's
    own live Turn must not hold back a receipt for a newer dispatch (#4014 review).
    An older callback can share a turn with a newer no-callback message. Live
    callback children are bounded by A's live Runs before their metadata is read.
    An idle receipt counts only for the dispatch it was sent for (``run_id``).
    """
    callback_mode = case((func.json_valid(agent_runs.c.metadata_json) == 1,
                          func.json_extract(agent_runs.c.metadata_json, "$.callback_mode")))
    source_session = case((func.json_valid(agent_runs.c.metadata_json) == 1,
                           func.json_extract(agent_runs.c.metadata_json, "$.source_session_id")))
    not_accepted = ~exists(select(message_deliveries.c.id).where(
        message_deliveries.c.id == agent_runs.c.delivery_id, message_deliveries.c.state == "accepted",
    ))
    # Exclude source-first history indexes from these two live probes. Unary
    # plus is a SQLite no-op here: the column and both compared values are text.
    source_kind = literal_column("+agent_runs.source_kind")
    live = func.unlikely(agent_runs.c.status.in_(_LIVE_RUN_STATUSES))
    own_receipt = or_(
        ~agent_runs.c.source_actor.startswith(IDLE_NOTICE_ACTOR_PREFIX),
        agent_runs.c.source_actor == f"{IDLE_NOTICE_ACTOR_PREFIX}{run_id or ''}",
    )
    return (
        # A report B is sending back to A has not entered the pair projection until
        # A accepts it; it is a return in flight. B's Runs to anyone else are not:
        # B's own delegate may work for hours (#4014 review).
        select(agent_runs.c.id).where(
            source_kind == "agent", agent_runs.c.source_actor == recipient,
            agent_runs.c.session_id == sender, live, not_accepted,
        ),
        select(agent_runs.c.id).where(
            agent_runs.c.session_id == recipient, agent_runs.c.callback_session_id == sender,
            agent_runs.c.callback_status == "pending",
            or_(func.coalesce(callback_mode, "") != "failure",
                agent_runs.c.status.in_(("failed", "canceled", "cancelled", "interrupted"))),
        ),
        select(agent_runs.c.id).where(
            agent_runs.c.session_id == sender, live,
            source_kind == "callback", source_session == recipient, not_accepted, own_receipt,
        ),
    )


def eligible_pair(
    conn: Connection, observation: dict[str, Any], *, sync_run_ids: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    """Recheck the pair and all wake-up facts under the caller's writer lock."""
    pair = conn.execute(select(session_delegations).where(
        session_delegations.c.sender_session_id == observation["sender_session_id"],
        session_delegations.c.recipient_session_id == observation["recipient_session_id"],
        session_delegations.c.run_id == observation["run_id"], session_delegations.c.state == "open",
    )).mappings().first()
    if pair is None:
        return None
    run = conn.execute(select(
        agent_runs.c.metadata_json, agent_runs.c.status, agent_runs.c.cancel_requested, agent_runs.c.created_at,
    ).where(agent_runs.c.id == pair["run_id"])).mappings().first()
    if run is None:
        return None
    metadata = _object(run["metadata_json"])
    if metadata.get("no_reply") is True:
        # An older same-epoch binary can open this pair during rollback.
        # Retire it even when pending work would otherwise defer the receipt.
        return {**dict(pair), "unavailable": True}
    if run["status"] in _CANCELED_RUN_STATUSES and _canceled_carry(conn, pair["run_id"]):
        return {**dict(pair), "unavailable": True}
    # History is never answered: a receipt is owed only for a dispatched Turn this
    # version ended, marked in the end it wrote. No clock is compared. Anything
    # unresolvable fails closed: no receipt, the pair stays as it is.
    turn = conn.execute(dispatched_turn_query(str(pair["run_id"]))).mappings().first()
    if turn is None or turn["state"] != "terminal":
        return None
    if _object(turn["terminal_evidence_json"]).get(RECEIPT_ELIGIBLE_EVIDENCE_KEY) is not True:
        return {**dict(pair), "unavailable": True}
    recipient = pair["recipient_session_id"]
    for session_id in (pair["sender_session_id"], recipient):
        session = conn.execute(select(agent_sessions.c.status).where(agent_sessions.c.id == session_id)).first()
        if session is None or session.status == "archived":
            return {**dict(pair), "unavailable": True}
    if any(_has_rows(conn, query) for query in pending_wake_queries(recipient)):
        return None
    # These are live controller waiters, not a durable promise which could
    # strand the pair after a restart. Probe each by PK before the terminal-read
    # acknowledgement below, closing the poll-versus-idle-notice race.
    for run_id in sync_run_ids:
        if _has_rows(conn, select(agent_runs.c.id).where(
            agent_runs.c.id == run_id, agent_runs.c.source_kind == "agent",
            agent_runs.c.source_actor == pair["sender_session_id"], agent_runs.c.session_id == recipient,
        )):
            return None
    if any(_has_rows(conn, query) for query in pending_return_queries(
        pair["sender_session_id"], recipient, str(pair["run_id"]),
    )):
        return None
    if run["cancel_requested"] or run["status"] in _CANCELED_RUN_STATUSES:
        # The dispatcher called it off; its failure notice, not a receipt, answers it.
        return {**dict(pair), "unavailable": True}
    return {**dict(pair), "metadata": metadata, "turn_id": turn["id"]}


def acknowledge_sync_return(engine, run_id: str) -> None:
    """Record this Run's inline return without answering an unrelated pair.

    A failure before acceptance says nothing about another open delegation. Once
    accepted, any return closes the pair, without matching replies to its latest Run.
    """
    from storage.agent_session_rows import reserve_write_lock
    from storage.background import OWED_FAILURE_NOTICE_KEY, run_update_event_transaction

    with run_update_event_transaction(engine) as conn:
        reserve_write_lock(conn)
        run = conn.execute(select(
            agent_runs.c.source_actor, agent_runs.c.session_id, agent_runs.c.metadata_json, message_deliveries.c.state,
            agent_runs.c.status, agent_runs.c.callback_session_id, agent_runs.c.callback_status,
        ).select_from(agent_runs.outerjoin(message_deliveries, agent_runs.c.delivery_id == message_deliveries.c.id)).where(
            agent_runs.c.id == run_id, agent_runs.c.source_kind == "agent",
            agent_runs.c.status.in_(("succeeded", "failed", "canceled")),
        )).mappings().first()
        if run is not None:
            metadata = _object(run["metadata_json"])
            # A proven failed start can precede even the Delivery row. Only
            # record its inline read; never answer a pair before acceptance.
            prewrite = _object(metadata.get(OWED_FAILURE_NOTICE_KEY)).get("dispatcher_owned_start_failure") is True
            if run["state"] is None and not prewrite:
                return
            if metadata.get("quota_wait") and (run["state"] == "accepted" or metadata.get("quota_stopped")):
                conn.execute(update(agent_runs).where(agent_runs.c.id == run_id).values(
                    metadata_json=json.dumps({**metadata, "quota_sync_read": True}), callback_status="skipped",
                ))
            elif ((run["state"] == "accepted" or prewrite) and run["status"] == "failed" and run["source_actor"]
                  and run["source_actor"] == run["callback_session_id"] and not run["callback_status"]):
                # An answered pair cannot prove which failed Run the inline
                # waiter read. Leave the callback free to arm on disconnect.
                conn.execute(update(agent_runs).where(agent_runs.c.id == run_id).values(
                    metadata_json=json.dumps({**metadata, "dispatcher_sync_read": True}),
                ))
            if run["state"] != "accepted":
                # Stop retired its own pair. Never answer a newer dispatch.
                return
            conn.execute(update(session_delegations).where(
                session_delegations.c.sender_session_id == run["source_actor"],
                session_delegations.c.recipient_session_id == run["session_id"],
                session_delegations.c.state.in_(("open", "notified")),
            ).values(state="answered", updated_at=datetime.now(timezone.utc).isoformat()))


def dispatch_origin_query(turn_id: str, session_id: str, *, prewrite: bool = False):
    from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID

    known_start = session_turns.c.start_receipt_outcome.in_(("accepted", "not_written"))
    if prewrite:
        # A live pre-write failure can precede its durable not_written receipt.
        known_start = or_(known_start, session_turns.c.start_receipt_outcome.is_(None))
    return select(agent_runs.c.id).select_from(
        session_turns.join(agent_runs, agent_runs.c.delivery_id == session_turns.c.initial_delivery_id)
        .join(agent_sessions, agent_sessions.c.id == agent_runs.c.source_actor)
    ).where(
        session_turns.c.id == turn_id, session_turns.c.session_id == session_id,
        known_start, agent_sessions.c.status == "active",
        agent_runs.c.session_id == session_id, agent_runs.c.run_type == "agent_run",
        agent_runs.c.source_kind == "agent", agent_runs.c.source_actor == agent_runs.c.callback_session_id,
        agent_runs.c.source_actor.not_in(("", session_id, WORKSPACE_NOTICE_SESSION_ID)),
    )


def dispatch_failure_origin(turn_id: str, session_id: str, *, prewrite: bool = False) -> str | None:
    """Identify a reserved Agent dispatch, never an Agent merely steering a person.

    The initial Delivery remains the Turn's identity after an unwritten start
    clears the Delivery's own turn_id. A carry rebinds the Run to a different
    Delivery; never infer ownership from the previous attempt or a parent Run.
    """
    from storage.agent_session_rows import is_bot_session_id, WORKSPACE_NOTICE_SESSION_ID
    from storage.db import get_cached_sqlite_engine

    if not turn_id or not session_id or is_bot_session_id(session_id) or session_id == WORKSPACE_NOTICE_SESSION_ID:
        return None
    with get_cached_sqlite_engine().connect() as conn:
        origin = conn.scalar(dispatch_origin_query(turn_id, session_id, prewrite=prewrite))
        if not origin or turn_took_person_input(conn, turn_id):
            return None
        return origin


def dispatch_return_query(run_id: str, *, prewrite: bool = False):
    child = agent_runs.alias("dispatch_callback")
    query = select(
        agent_runs.c.callback_status, agent_runs.c.metadata_json, child.c.id, child.c.status,
    ).select_from(agent_runs.outerjoin(child, (
        (child.c.id == agent_runs.c.callback_run_id) & (child.c.parent_run_id == agent_runs.c.id)
        & (child.c.source_kind == "callback") & (child.c.session_id == agent_runs.c.callback_session_id)
    ))).where(agent_runs.c.id == run_id)
    if prewrite:
        # No initial Delivery is required for a positively stamped failed
        # start. Recheck its actual sender in the same read as the return.
        query = query.join(agent_sessions, agent_sessions.c.id == agent_runs.c.source_actor).where(
            agent_sessions.c.status == "active", agent_runs.c.run_type == "agent_run",
            agent_runs.c.source_kind == "agent", agent_runs.c.source_actor == agent_runs.c.callback_session_id,
            agent_runs.c.source_actor != agent_runs.c.session_id,
        )
    return query


def dispatch_return_state(engine, run_id: str, *, waiting: bool, prewrite: bool = False) -> tuple[str | None, str | None]:
    """Read this Run's return and child together, not a stale notice-list snapshot.

    A succeeded callback reaches the dispatcher even when a person cannot
    see its receipt. Enqueue alone does not: a missing/canceled child cannot
    discharge the notice. Keep the child id for independent failure routing.
    """
    with engine.connect() as conn:
        row = conn.execute(dispatch_return_query(run_id, prewrite=prewrite)).first()
    if row is None:
        return None, None
    status, metadata, child_id, child_status = row
    if not status:
        if _object(metadata).get("dispatcher_sync_read") is True:
            return "inline", None
        return ("pending" if waiting else None), None
    if status != "sent":
        return ("pending" if status == "pending" else "failed"), child_id
    if child_status in _LIVE_RUN_STATUSES:
        return "pending", child_id
    return ("sent" if child_status == "succeeded" else "failed"), child_id


def dispatched_turn_query(run_id: str):
    """The Turn that took a dispatched Run's input: three primary-key lookups."""
    return (
        select(
            session_turns.c.id, session_turns.c.state, session_turns.c.terminal_at,
            session_turns.c.terminal_evidence_json,
        )
        .select_from(
            agent_runs.join(message_deliveries, message_deliveries.c.id == agent_runs.c.delivery_id)
            .join(session_turns, session_turns.c.id == message_deliveries.c.turn_id)
        )
        .where(agent_runs.c.id == run_id)
    )


_TURN_INDEX = "ix_message_deliveries_turn"


def _person_input_query(turn_id: str, *, pinned: bool = True, own: bool = False):
    # Show deliberately displays the human action as a Harness message, but keeps
    # its specific sender name at admission, separate from the text it delivers.
    from core.show_session_events import SHOW_TRIGGER_KIND
    from storage.message_deliveries import OWNER_TOPIC_REASON

    # A topic can steer a delegated Turn. Even batched, each accepted
    # Delivery retains its private first admission event. Never quote that
    # Turn back to a different Session, even if Topics was since disabled.
    # A state-only SEARCH walks every accepted Delivery on negative checks.
    hint = f" INDEXED BY {_TURN_INDEX}" if pinned else ""
    # A continuation inherits its mark, also from a predecessor whose late input stayed unclear.
    # That withholds the text, but it is no message of this Turn.
    return text(
        f"SELECT messages.id FROM message_deliveries{hint} "
        "CROSS JOIN messages ON messages.id = message_deliveries.message_id "
        "WHERE message_deliveries.turn_id = :turn_id AND message_deliveries.state = 'accepted' "
        # An emoji on a message is a person's too, but holds no words of his and is owed no answer.
        "AND ((messages.author = 'user' AND NOT (messages.type = 'agent_initiated' AND json_valid(messages.metadata_json) "
        "AND json_extract(messages.metadata_json, '$.reaction') IS 1)) "
        "OR (messages.author = 'harness' AND (messages.author_name IN :names "
        "OR (messages.author_name = 'failure_continuation' AND :inherited AND instr(message_deliveries.delivery_history_json, :private_carry) > 0) "
        "OR (messages.author_name = 'quota_continuation' AND :inherited AND instr(message_deliveries.delivery_history_json, :private_quota) > 0) "
        "OR CASE WHEN instr(message_deliveries.delivery_history_json, :topic) > 0 THEN "
        "CASE WHEN json_valid(message_deliveries.delivery_history_json) THEN "
        "json_extract(message_deliveries.delivery_history_json, '$.events[0].policy.reason') = :topic "
        "ELSE :inherited END END))) LIMIT 1"
    ).bindparams(turn_id=turn_id, topic=OWNER_TOPIC_REASON, private_quota='"quota_person_input":true',
                 private_carry='"continued_person_input":true', inherited=not own).bindparams(
        bindparam("names", tuple(SHOW_TRIGGER_KIND.values()), expanding=True)
    )


@track_read_op("person_input")
def turn_took_person_input(conn: Connection, turn_id: str, *, own: bool = False) -> bool:
    """Whether this Turn accepted input from a person, at start or in a later steer.

    ``own`` asks for a message on record in this very Turn: what may be said, not what must be withheld.
    """
    with try_read_index(_TURN_INDEX):
        return conn.execute(_person_input_query(turn_id, own=own)).first() is not None
    return conn.execute(_person_input_query(turn_id, pinned=False, own=own)).first() is not None


def dispatched_turn_reply(conn: Connection, run_id: str) -> str:
    """The last reply of the Turn that took the dispatched Run's input, or "".

    Not the Session's latest reply: that can be hours old and about something
    else (11-15 retro, 10:08 receipt quoting 04:33).
    """
    from storage.message_deliveries import turn_last_reply

    turn = conn.execute(dispatched_turn_query(run_id)).mappings().first()
    if turn is None or _object(turn["terminal_evidence_json"]).get("speaks_by_send") is True:
        return ""
    # The final reply a Turn ends with is in its terminal evidence; a Turn that ends
    # without one records the last reply it delivered (``record_turn_reply``).
    final = _object(turn["terminal_evidence_json"]).get("result_text")
    return str(final or turn_last_reply(conn, str(turn["id"])) or "")
