"""Who owes whom an answer: for each directed pair of Sessions the latest letter that opened something.

Read from the letters (Product, 2026-12-28): one that wants an answer and does not itself answer opens a debt, any word
back settles it. Runtime reports settle one without asking for anything in return.
"""
from __future__ import annotations

import json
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
    run_definitions,
    session_delegations,
    session_turns,
    vault_requests,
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
            agent_runs.c.callback_terminal_turn_id,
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
        actor = str(run["source_actor"] or "")
        if run["source_kind"] == "callback" and actor.startswith(IDLE_NOTICE_ACTOR_PREFIX):
            continue  # That somebody is idle answers nothing. A word of his that comes later still does.
        reverse = update(session_delegations).where(
            session_delegations.c.sender_session_id == recipient,
            session_delegations.c.recipient_session_id == sender,
            session_delegations.c.state.in_(("open", "notified")),
        )
        if run["source_kind"] == "callback":
            # That work did not complete is said of the Runs this notice stands for, not of a letter he wrote meanwhile. One
            # notice stands for all of a Turn, also for those that are not linked to it yet; and one that names no Turn, for
            # inputs carried on until they were given up, for all that are linked to it.
            covered = agent_runs.alias("covered")
            stands_for = [covered.c.id == run["parent_run_id"], covered.c.callback_run_id == run["id"]]
            if turn := run["callback_terminal_turn_id"]:  # What ``enqueue_callback_run`` knows the others of this Turn by.
                stands_for.append(_json_fact(covered.c.metadata_json, "turn_id") == turn)
            reverse = reverse.where(exists(select(covered.c.id).where(covered.c.id == session_delegations.c.run_id, or_(*stands_for))))
        answered = conn.execute(reverse.values(state="answered", updated_at=at)).rowcount
        facts = _object(run["metadata_json"])
        # A word back opens nothing, whether it names the letter it answers or only settles one. It can hold a question or be
        # a mere thank-you: the record cannot tell, so nobody is said to owe an answer to it.
        if run["source_kind"] != "agent" or facts.get("no_reply") is True or facts.get("answers") is not None or answered:
            continue

        values = dict(
            sender_session_id=sender, recipient_session_id=recipient,
            message_id=message_id, run_id=run["id"], state="open", notice_run_id=None, updated_at=at,
        )
        conn.execute(insert(session_delegations).values(**values).on_conflict_do_update(
            index_elements=[session_delegations.c.sender_session_id, session_delegations.c.recipient_session_id],
            set_={key: value for key, value in values.items() if key not in {"sender_session_id", "recipient_session_id"}},
        ))


def waited_for(conn: Connection, session_id: str, authors) -> set[str]:
    """Those of ``authors`` from whom this Session waits for a word: the next one of theirs that it takes in settles it."""
    return set(conn.scalars(select(session_delegations.c.recipient_session_id).where(
        session_delegations.c.sender_session_id == session_id, session_delegations.c.recipient_session_id.in_(authors),
        session_delegations.c.state.in_(("open", "notified")),
    )).all())


def opened_by_message_query(recipient: str, message_id: str):
    """One accepted Message may open several pairs; one wake covers all of them."""
    return select(session_delegations.c.run_id).where(
        session_delegations.c.recipient_session_id == recipient,
        session_delegations.c.message_id == message_id,
        session_delegations.c.state == "open",
    ).limit(1)


def candidate_query(*, limit: int, cursor: str | None = None, occupied: frozenset[str] = frozenset()):
    """Page only pending pairs, never the Run/Message history."""
    query = (
        select(session_delegations,
               agent_runs.c.id.label("dispatch_run_id"),
               agent_runs.c.metadata_json.label("dispatch_metadata"),
               agent_runs.c.status.label("dispatch_status"),
               agent_runs.c.cancel_requested.label("dispatch_cancel_requested"),
               message_deliveries.c.state.label("delivery_state"),
               session_turns.c.id.label("dispatch_turn_id"),
               session_turns.c.state.label("dispatch_state"),
               session_turns.c.terminal_evidence_json.label("dispatch_terminal_evidence_json"))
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


def _json_fact(column, key: str):
    return func.json_extract(case((func.json_valid(column) == 1, column)), f"$.{key}")


def _run_fact(key: str):
    return _json_fact(agent_runs.c.metadata_json, key)


#: Nobody has taken this letter in yet: only once somebody has does the pair say who owes an answer.
_NOT_ACCEPTED = ~exists(select(message_deliveries.c.id).where(
    message_deliveries.c.id == agent_runs.c.delivery_id, message_deliveries.c.state == "accepted",
))


def own_work_queries(session_id: str, since: str):
    """Session-keyed probes for what a Session is doing, is about to do, or waits for, besides a letter it can be told of.

    A live or waiting Turn, queued input, a live Run for it; a Watch or job, a one-time Task or plan that is due, made after
    it took in the letter (``since``); a letter of its own that nobody has taken in yet; an approval of the user. A recurring
    Task and an older patrol say nothing about this matter: they come tomorrow as well (Product, 2026-12-28).
    """
    requester = func.json_extract(case((func.json_valid(vault_requests.c.requester) == 1, vault_requests.c.requester)), "$.session_id")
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
        select(run_definitions.c.id).where(
            run_definitions.c.session_id == session_id, run_definitions.c.enabled == 1, run_definitions.c.created_at > since,
            run_definitions.c.deleted_at.is_(None), run_definitions.c.retired_at.is_(None),
            or_(run_definitions.c.definition_type == "watch", run_definitions.c.schedule_type == "at"),
        ),
        select(agent_runs.c.id).where(
            agent_runs.c.source_kind == "agent", agent_runs.c.source_actor == session_id,
            agent_runs.c.status.in_(_LIVE_RUN_STATUSES), _NOT_ACCEPTED, func.coalesce(_run_fact("no_reply"), 0) != 1,
        ),
        select(vault_requests.c.id).where(vault_requests.c.status.in_(("pending", "signing")), requester == session_id),
        # Decided and not yet told: the word is on its way.
        select(vault_requests.c.id).where(vault_requests.c.callback_status == "pending", requester == session_id),
    )


class _ScanCache:
    """Single-snapshot read memo shared across rows inside one ``DelegationSafetyNet.scan`` call.

    Never persisted across scans and never used under the writer lock in ``_notify``.
    """

    __slots__ = (
        "slip_enabled", "session_status", "has_news", "waits",
        "own_work_fast", "watch_work", "own_work_tail", "open_children",
    )

    def __init__(self) -> None:
        self.slip_enabled: bool | None = None
        self.session_status: dict[str, str | None] = {}
        self.has_news: dict[str, bool] = {}
        self.waits: dict[str, tuple[Any, ...]] = {}
        self.own_work_fast: dict[str, bool] = {}
        self.watch_work: dict[tuple[str, str], bool] = {}
        self.own_work_tail: dict[str, bool] = {}
        self.open_children: dict[str, list[tuple[str, str]]] = {}

    def prefetch_session_statuses(self, conn: Connection, session_ids: list[str]) -> None:
        missing = sorted({sid for sid in session_ids if sid and sid not in self.session_status})
        if not missing:
            return
        for sid in missing:
            self.session_status[sid] = None
        for row in conn.execute(
            select(agent_sessions.c.id, agent_sessions.c.status).where(agent_sessions.c.id.in_(missing))
        ):
            self.session_status[row[0]] = row[1]

    def get_session_status(self, conn: Connection, session_id: str) -> str | None:
        if session_id not in self.session_status:
            row = conn.execute(select(agent_sessions.c.status).where(agent_sessions.c.id == session_id)).first()
            self.session_status[session_id] = None if row is None else row.status
        return self.session_status[session_id]


def _has_own_work(conn: Connection, session_id: str, since: str, *, cache: _ScanCache | None = None) -> bool:
    queries = own_work_queries(session_id, since)
    if cache is None:
        return any(_has_rows(conn, query) for query in queries)
    # Preserve own_work_queries short-circuit order: fast live-turn/delivery/run
    # probes [0..3], then since-dependent watches/at-tasks [4], then heavier
    # outgoing-run and vault probes [5..7].
    fast_busy = cache.own_work_fast.get(session_id)
    if fast_busy is None:
        fast_busy = any(_has_rows(conn, queries[idx]) for idx in (0, 1, 2, 3))
        cache.own_work_fast[session_id] = fast_busy
    if fast_busy:
        return True
    key = (session_id, since)
    watch_busy = cache.watch_work.get(key)
    if watch_busy is None:
        watch_busy = _has_rows(conn, queries[4])
        cache.watch_work[key] = watch_busy
    if watch_busy:
        return True
    tail_busy = cache.own_work_tail.get(session_id)
    if tail_busy is None:
        tail_busy = any(_has_rows(conn, queries[idx]) for idx in (5, 6, 7))
        cache.own_work_tail[session_id] = tail_busy
    return tail_busy


def _goes_on(conn: Connection, session_id: str, since: str, *, cache: _ScanCache | None = None) -> bool:
    """Whether anything will still move this Session by itself, also through those whose answer it waits for.

    Somebody in that chain who is at work will answer or be told of. Somebody at its end who does nothing any more and owes
    an answer is told of to the one before him, who wakes. Where neither is there, they all wait for each other: a circle
    in which nobody would ever be told.

    What it waits for by name (``storage.matters``) counts as well: an answer of the user like an approval, a matter of
    somebody else like a letter. Its maker is asked once where it stands; once he was, nothing more will come of his rest.
    """
    from storage import matters, turn_speech

    if cache is None:
        by_name = turn_speech.slip_enabled(conn)  # Switched off, nobody ends a matter any more.
    else:
        if cache.slip_enabled is None:
            cache.slip_enabled = turn_speech.slip_enabled(conn)
        by_name = cache.slip_enabled
    # Two letters can lead to the same Session. For the older one a Watch may count that is too old for the later one.
    seen, todo = {}, [(session_id, since, False)]
    while todo:
        current, since, heard_of = todo.pop()
        if (current, heard_of) in seen and since >= seen[current, heard_of]:
            continue
        seen[current, heard_of] = since
        if _has_own_work(conn, current, since, cache=cache):
            return True
        if cache is None:
            has_news = matters.has_news(conn, current)
        else:
            has_news = cache.has_news.get(current)
            if has_news is None:
                has_news = matters.has_news(conn, current)
                cache.has_news[current] = has_news
        if has_news:
            return True
        if by_name:
            if cache is None:
                waits = matters.waits(conn, current)
            else:
                waits = cache.waits.get(current)
                if waits is None:
                    waits = tuple(matters.waits(conn, current))
                    cache.waits[current] = waits
        else:
            waits = ()
        if matters.user_is_awaited(conn, waits):
            return True
        if cache is None:
            children = conn.execute(select(session_delegations.c.recipient_session_id, session_delegations.c.updated_at).select_from(session_delegations.join(
                agent_sessions, agent_sessions.c.id == session_delegations.c.recipient_session_id,
            )).where(
                session_delegations.c.sender_session_id == current, session_delegations.c.state == "open",
                agent_sessions.c.status != "archived",
            )).all()
        else:
            children = cache.open_children.get(current)
            if children is None:
                children = list(conn.execute(select(session_delegations.c.recipient_session_id, session_delegations.c.updated_at).select_from(session_delegations.join(
                    agent_sessions, agent_sessions.c.id == session_delegations.c.recipient_session_id,
                )).where(
                    session_delegations.c.sender_session_id == current, session_delegations.c.state == "open",
                    agent_sessions.c.status != "archived",
                )).all())
                cache.open_children[current] = children
        others = [*((*each, True) for each in children), *matters.makers(conn, waits)]
        if not others and heard_of:
            return True
        todo.extend(others)
    return False


def does_nothing(conn: Connection, session_id: str, since: str) -> bool:
    """Whether nothing will move this Session by itself any more, as the notice of an unanswered letter asks it."""
    return not _goes_on(conn, session_id, since)


def pending_return_queries(sender: str, recipient: str, run_id: str | None = None):
    """A return B→A still on its way defers the notice, not just the latest Run's callback.

    "On its way" means not yet accepted by A: once A accepted it, A has it, and A's
    own live Turn must not hold back a receipt for a newer dispatch (#4014 review).
    Live notices are bounded by A's live Runs before their metadata is read.
    An idle notice counts only for the dispatch it was sent for (``run_id``).
    """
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
            agent_runs.c.session_id == sender, live, _NOT_ACCEPTED,
        ),
        select(agent_runs.c.id).where(
            agent_runs.c.session_id == recipient, agent_runs.c.callback_session_id == sender,
            agent_runs.c.callback_status == "pending",
            agent_runs.c.status.in_(("failed", "canceled", "cancelled", "interrupted")),
        ),
        select(agent_runs.c.id).where(
            agent_runs.c.session_id == sender, live,
            source_kind == "callback", _run_fact("source_session_id") == recipient, _NOT_ACCEPTED, own_receipt,
        ),
    )


def eligible_pair(
    conn: Connection,
    observation: dict[str, Any],
    *,
    prefetched: Any | None = None,
    cache: _ScanCache | None = None,
) -> dict[str, Any] | None:
    """A debt whose Session does nothing any more and waits for nothing: rechecked under the caller's writer lock."""
    from storage import matters

    if prefetched is not None:
        pair = observation
        if prefetched["dispatch_run_id"] is None:
            return None
        run_metadata_raw = prefetched["dispatch_metadata"]
        run_status = prefetched["dispatch_status"]
        run_cancel_requested = prefetched["dispatch_cancel_requested"]
    else:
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
        run_metadata_raw = run["metadata_json"]
        run_status = run["status"]
        run_cancel_requested = run["cancel_requested"]
    metadata = _object(run_metadata_raw)
    if metadata.get("no_reply") is True:
        # An older same-epoch binary can open this pair during rollback.
        # Retire it even when pending work would otherwise defer the receipt.
        return {**dict(pair), "unavailable": True}
    if run_status in _CANCELED_RUN_STATUSES and _canceled_carry(conn, pair["run_id"]):
        return {**dict(pair), "unavailable": True}
    # History is never answered: a receipt is owed only for a dispatched Turn this
    # version ended, marked in the end it wrote. No clock is compared. Anything
    # unresolvable fails closed: no receipt, the pair stays as it is.
    if prefetched is not None:
        turn_id = prefetched["dispatch_turn_id"]
        turn_state = prefetched["dispatch_state"]
        turn_evidence = prefetched["dispatch_terminal_evidence_json"]
    else:
        turn = conn.execute(dispatched_turn_query(str(pair["run_id"]))).mappings().first()
        turn_id = None if turn is None else turn["id"]
        turn_state = None if turn is None else turn["state"]
        turn_evidence = None if turn is None else turn["terminal_evidence_json"]
    if turn_id is None or turn_state != "terminal":
        return None
    if _object(turn_evidence).get(RECEIPT_ELIGIBLE_EVIDENCE_KEY) is not True:
        return {**dict(pair), "unavailable": True}
    recipient = pair["recipient_session_id"]
    for session_id in (pair["sender_session_id"], recipient):
        if cache is not None:
            status = cache.get_session_status(conn, session_id)
        else:
            session = conn.execute(select(agent_sessions.c.status).where(agent_sessions.c.id == session_id)).first()
            status = None if session is None else session.status
        if status is None or status == "archived":
            return {**dict(pair), "unavailable": True}
    if _goes_on(conn, recipient, pair["updated_at"], cache=cache):
        return None
    if any(_has_rows(conn, query) for query in pending_return_queries(
        pair["sender_session_id"], recipient, str(pair["run_id"]),
    )):
        return None
    sender_id = pair["sender_session_id"]
    if cache is None:
        sender_has_news = matters.has_news(conn, sender_id)
    else:
        sender_has_news = cache.has_news.get(sender_id)
        if sender_has_news is None:
            sender_has_news = matters.has_news(conn, sender_id)
            cache.has_news[sender_id] = sender_has_news
    if sender_has_news:  # Which can be the very word back.
        return None
    if run_cancel_requested or run_status in _CANCELED_RUN_STATUSES:
        # The dispatcher called it off; its failure notice, not a receipt, answers it.
        return {**dict(pair), "unavailable": True}
    return {**dict(pair), "metadata": metadata, "turn_id": turn_id}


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
    from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID, is_bot_session, is_bot_session_id
    from storage.db import get_cached_sqlite_engine

    if not turn_id or not session_id or is_bot_session_id(session_id) or session_id == WORKSPACE_NOTICE_SESSION_ID:
        return None
    with get_cached_sqlite_engine().connect() as conn:
        if is_bot_session(conn, session_id):
            return None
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


def dispatch_return_state(engine, run_id: str, *, prewrite: bool = False) -> tuple[str | None, str | None]:
    """Read this Run's return and child together, not a stale notice-list snapshot.

    A succeeded callback reaches the dispatcher even when a person cannot
    see its receipt. Enqueue alone does not: a missing/canceled child cannot
    discharge the notice. Keep the child id for independent failure routing.
    """
    with engine.connect() as conn:
        row = conn.execute(dispatch_return_query(run_id, prewrite=prewrite)).first()
    if row is None:
        return None, None
    status, _, child_id, child_status = row
    if not status:
        return None, None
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
