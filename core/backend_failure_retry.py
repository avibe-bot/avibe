"""User-requested continuation of one authoritative failed Turn.

The notice links to an existing Delivery, not a second execution state machine.
All writers call these helpers while holding the SQLite writer reservation.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from typing import Any, Callable, Iterator

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.engine import Connection

from core.agent_input import RETRY_HARNESS_SOURCE, format_harness_time
from core.input_admission import HarnessFact, InputEnvelope, InputSender, admit_input
from storage import message_deliveries as deliveries, messages_service
from storage.delivery_states import DELIVERY_STATES, policy_for
from storage.message_deliveries import (
    FAILURE_RETRY_HISTORY_KIND,
    failure_retry_binding as retry_binding,
)
from storage.models import agent_sessions, message_deliveries, messages, session_turns

class RetryUnavailable(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _workspace_notice(conn: Connection, session_id: str, notice_id: str) -> dict[str, Any] | None:
    """A workspace-addressed notice of a failed Turn of ``session_id``, as that Session's notice.

    The notice row stays in the workspace Session (``row_session_id``); its Turn and
    Session are the ones its ``failure_id`` names, never ones a caller supplies.
    """
    from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID

    notice = messages_service.get_message(conn, notice_id, session_id=WORKSPACE_NOTICE_SESSION_ID)
    if notice is None:
        return None
    source_session_id, turn_id = deliveries.workspace_notice_source(conn, notice.get("metadata") or {})
    if source_session_id != session_id or not turn_id:
        return None
    return {
        **notice,
        "session_id": session_id,
        "row_session_id": WORKSPACE_NOTICE_SESSION_ID,
        "metadata": {**(notice.get("metadata") or {}), "turn_id": turn_id},
    }


def notice_retryable(notice: dict[str, Any] | None) -> bool:
    """Whether a notice can carry a retry at all; the read and the press share this."""
    metadata = (notice or {}).get("metadata") or {}
    return not (
        notice is None
        or notice.get("type") != "notify"
        or notice.get("author") != "agent"
        or notice.get("source") != "agent"
        or metadata.get("event") != "backend_failure"
        or not metadata.get("failure_id")
        or not metadata.get("turn_id")
        or metadata.get("detached")
        # The message itself stands in the chat as not sent, and is sent again from there.
        or metadata.get("input_unsent")
        # The Turn's running commands continue as Watches: a retry would run them twice.
        or metadata.get("watch_ids")
    )


def _notice(conn: Connection, session_id: str, notice_id: str) -> dict[str, Any]:
    notice = messages_service.get_message(conn, notice_id, session_id=session_id, plain_quota=False)
    if notice is None:
        notice = _workspace_notice(conn, session_id, notice_id)
    if not notice_retryable(notice):
        raise RetryUnavailable("retry_not_available")
    assert notice is not None
    return notice


def _private_retry(conn, notice):
    from storage import turn_speech

    meta = notice['metadata']
    if meta.get('retry_owner_only') or turn_speech.private_retry(conn, meta['turn_id']):
        if not turn_speech.keeps_topics(conn, notice['session_id'], 'vibey'):
            raise RetryUnavailable('retry_not_available')
        return True
    return False


def _retained_inputs(conn: Connection, turn: dict[str, Any]) -> list[dict[str, Any]]:
    """Recover the exact unwritten batch, without recreating its snapshots."""
    retained = []
    for row in conn.execute(
        select(message_deliveries)
        .where(message_deliveries.c.session_id == turn["session_id"])
        .where(message_deliveries.c.state == "queued")
        .order_by(message_deliveries.c.submitted_at, message_deliveries.c.id)
    ).mappings():
        delivery = dict(row)
        events = json.loads(delivery["delivery_history_json"]).get("events", [])
        attempts = [event for event in events if event.get("kind") == "start"]
        last = attempts[-1] if attempts else {}
        claimed = next(
            (event for event in reversed(attempts) if event.get("outcome") in {"claimed", "opened"}),
            {},
        )
        if (
            claimed.get("turn_id") == turn["id"]
            and last.get("outcome") == "not_written"
            and not delivery.get("message_id")
            and not delivery.get("current_attempt_id")
        ):
            retained.append(delivery)
    if not any(row["id"] == turn["initial_delivery_id"] for row in retained):
        raise RetryUnavailable("retry_original_unavailable")
    return retained


def work_finished_since(conn: Connection, turn: dict[str, Any]) -> bool:
    """Every accepted input must have finished, including steers beside a carried report."""
    from storage import quota_continuations

    def root(row):
        return (deliveries.turn_carry(row) or {}).get("original_id", row["id"])

    sid = turn["session_id"]
    later = conn.execute(text("""
        SELECT later.rowid, later.id, later.terminal_outcome
        FROM session_turns AS source CROSS JOIN session_turns AS later INDEXED BY ix_session_turns_session_outcome
        WHERE source.id=:tid AND later.rowid > source.rowid AND later.session_id=:sid
        AND later.terminal_outcome IN ('failed', 'completed')
    """), {"tid": turn["id"], "sid": sid}).all()
    if not any(outcome == "completed" for _, _, outcome in later):
        return False
    pending = {root(row) for row in deliveries.deliveries_for_turn(conn, turn["id"]) if row["state"] == "accepted"}
    if not pending:
        return False
    # A quota attempt takes all the work of each cut it continues. Ordinary
    # carries take just their own inputs, possibly in separate Turns.
    work = {turn["id"]: pending.copy()}
    for _, tid, outcome in sorted(later):
        taken = set()
        for row in deliveries.deliveries_for_turn(conn, tid):
            if row["state"] == "accepted":
                taken.add(root(row))
                for cut in quota_continuations.cuts(row):
                    taken.update(work.get(cut["cut_turn_id"], ()))
        if outcome == "completed":
            pending.difference_update(taken)
            if not pending:
                # A late accepted report can have its own carry outside the wait.
                with conn.execute(select(message_deliveries.c.id, message_deliveries.c.delivery_history_json).where(
                    message_deliveries.c.session_id == sid, message_deliveries.c.state.in_(("queued", "reserved")),
                )) as waiting:
                    return not any(root(row) in work[turn["id"]] for row in waiting.mappings())
        elif taken & pending:
            work[tid] = taken & pending
    return False


def _claude_resume_fact(turn, metadata, native):
    """A live failure must name its client. Only restart recovery has no client to ask."""
    if not isinstance(native, str) or not native.strip():
        return None
    fact = metadata.get("claude_resume", metadata.get("claude_process_exited"))
    if isinstance(fact, dict) and fact.get("native") == native:
        return fact
    if ("claude_resume" not in metadata and "claude_process_exited" not in metadata
            and (turn["settled_by"] == "restarted" or turn["terminal_evidence_kind"] == "restart_runtime_missing")):
        return {"native": native}
    return None


def claude_retry_available(conn: Connection, metadata: dict[str, Any]) -> bool:
    """The public notice's turn_id offers Retry. Keep unwritten originals independent of resume."""
    t, s = session_turns.c, agent_sessions.c
    turn = conn.execute(select(
        t.terminal_outcome, t.settled_by, t.terminal_evidence_kind, s.native_session_id, s.agent_backend,
    ).join(agent_sessions, s.id == t.session_id).where(t.id == metadata["turn_id"])).mappings().one_or_none()
    if turn is None:
        return False
    if turn["terminal_outcome"] == "not_written":
        return True
    # Live notices can be published before the terminal writer has classified a pre-write failure.
    if turn["terminal_outcome"] != "failed" and not ("claude_resume" in metadata or "claude_process_exited" in metadata):
        return True
    return turn["agent_backend"] == "claude" and _claude_resume_fact(turn, metadata, turn["native_session_id"]) is not None


def _validate_boundary(
    conn: Connection,
    notice: dict[str, Any],
    *,
    exclude_ids: set[str],
) -> dict[str, Any]:
    session_id = notice["session_id"]
    turn_id = notice["metadata"]["turn_id"]
    session = conn.execute(select(agent_sessions).where(agent_sessions.c.id == session_id)).mappings().one_or_none()
    turn = deliveries.get_turn(conn, turn_id)
    if (
        session is None
        or session["status"] != "active"
        or session["visibility"] == "system"
        or turn is None
        or turn["session_id"] != session_id
        # A continuation belongs to the backend that ran the Turn. An input that
        # never reached it (``not_written``) belongs to no backend yet, so it may
        # run wherever the session routes now: that is how "continue on Vibey"
        # retries a message whose Agent was disabled.
        or (turn["backend"] != session["agent_backend"] and turn["terminal_outcome"] != "not_written")
    ):
        raise RetryUnavailable("retry_not_available")
    if turn["backend"] == "claude" and turn["terminal_outcome"] == "failed":
        # Read the private proof even for workspace notices. The public row never carries it.
        raw = conn.scalar(select(messages.c.metadata_json).where(messages.c.id == notice.get("id")))
        fact = _claude_resume_fact(turn, json.loads(raw or "{}"), session["native_session_id"])
        if not fact:
            raise RetryUnavailable("retry_stale")
        turn["claude_exit_code"] = fact.get("code")
        turn["claude_native"] = fact["native"]
    if has_newer_work(conn, turn) or work_finished_since(conn, turn):
        raise RetryUnavailable("retry_stale")
    return _validate_retry_inputs(conn, turn, exclude_ids)


def has_newer_work(conn: Connection, turn: dict[str, Any]) -> bool:
    session_id, turn_id = turn["session_id"], turn["id"]
    # Stale once anything newer than this failure ran or runs: a live Turn, or a
    # Turn that took an input no failed or stopped Turn carried, or one whose
    # inputs left it (a Turn stopped before its write). Turns of carried inputs
    # only, already ended, do not count: a press must still work after them.
    source_created = conn.execute(
        select(session_turns.c.created_at).where(session_turns.c.id == turn_id)
    ).scalar_one_or_none()
    membership = select(message_deliveries.c.id).where(message_deliveries.c.turn_id == session_turns.c.id)
    newer_work = (
        select(session_turns.c.id)
        .where(session_turns.c.session_id == session_id, session_turns.c.id != turn_id)
        .where(or_(
            session_turns.c.created_at > source_created,
            and_(session_turns.c.created_at == source_created, session_turns.c.id > turn_id),
        ))
        .where(or_(
            session_turns.c.state != "terminal",
            ~membership.exists(),
            membership.where(
                ~message_deliveries.c.delivery_history_json.like('%"kind":"turn_carry"%')
            ).exists(),
        ))
        .limit(1)
    )
    return source_created is None or conn.execute(newer_work).first() is not None


def _validate_retry_inputs(conn: Connection, turn: dict[str, Any], exclude_ids: set[str]) -> dict[str, Any]:
    session_id = turn["session_id"]
    if turn["state"] != "terminal":
        raise RetryUnavailable("retry_busy")
    if turn["terminal_outcome"] not in {"failed", "not_written"} or turn["settled_by"] in {
        "stopped",
        "agent_run_canceled",
        "session_archive",
    }:
        raise RetryUnavailable("retry_not_available")
    if turn["terminal_outcome"] == "failed" and turn["start_receipt_outcome"] != "accepted":
        raise RetryUnavailable("retry_acceptance_unknown")
    # A reserved/unknown input is just as important as an active Turn: it may
    # already have an owner on its way to admission.
    c = message_deliveries.c
    live = [state for state in DELIVERY_STATES if policy_for(state).ordering != "terminal"]
    pending = conn.execute(
        select(c.id, c.state, c.delivery_history_json, c.priority, c.submitted_at)
        .where(c.session_id == session_id, c.state.in_(live))
    ).mappings().all()

    # Only an unwritten retry keeps its place. Check the entire retained prefix
    # both on the press and at admission; later queued inputs wait for that head.
    def position(row):
        return row["priority"] != "p1", row["submitted_at"], row["id"]

    last = None
    if turn["terminal_outcome"] == "not_written":
        # A sibling removed from the queue meanwhile is terminal, not another owner.
        retained = [row for row in pending if row["id"] in exclude_ids]
        if (not retained or any(row["state"] != "queued" for row in retained)
                or deliveries.active_turn(conn, session_id)):
            raise RetryUnavailable("retry_pending_input")
        last = max(map(position, retained))
    for row in pending:
        if row["id"] in exclude_ids:
            continue
        if last and position(row) > last and deliveries.failure_retry_state(row) == "queued":
            continue
        # Inputs parked behind a failing model wait for exactly this: the next start.
        if row["state"] != "queued" or not deliveries.waiting_for_external_input(row):
            raise RetryUnavailable("retry_pending_input")
    return turn


def pending_carry_wakes(conn: Connection, delivery: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """A recovery trial may have taken the first sibling before this wake arrived."""
    binding = retry_binding(delivery)
    if not binding or not binding.get("carry_wake"):
        return
    for delivery_id in binding["delivery_ids"]:
        row = deliveries.get_delivery(conn, delivery_id)
        if (
            row and row["session_id"] == delivery["session_id"] and row["state"] == "queued"
            and deliveries.failure_retry_state(row) == "reserved"
            and (retry_binding(row) or {}).get("notice_id") == binding["notice_id"]
        ):
            yield row


def existing_retry(
    conn: Connection,
    session_id: str,
    notice_id: str,
    *,
    notice: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The retry this notice already owns, when a repeated click must resolve to it.

    An admitted or reserved retry is returned as it is: a duplicate click wakes the
    same owner (even after a lost response) instead of creating, or re-deciding, a
    second one. A link to a Delivery this notice does not own is refused.
    """
    notice = notice if notice is not None else _notice(conn, session_id, notice_id)
    from storage import quota_continuations

    owner = quota_continuations.pending(conn, session_id)
    if owner:
        from storage import quota_notices

        # After a try that failed the wait is a new one, and hangs on the notice of the first cut as before.
        shown = quota_notices.display_wait(conn, session_id, timed=False) or {}
        if notice_id in shown or any(
            event["cut_turn_id"] == notice["metadata"]["turn_id"] for event in quota_continuations.cuts(owner)
        ):
            return owner
    link = notice["content"].get("failure_retry") or {}
    existing = deliveries.get_delivery(conn, str(link.get("delivery_id") or ""))
    if existing is None or existing["session_id"] != session_id:
        return None
    binding = retry_binding(existing)
    if binding is None or binding.get("notice_id") != notice_id:
        raise RetryUnavailable("retry_not_available")
    if binding.get("carry_wake") and (pending := next(pending_carry_wakes(conn, existing), None)):
        return pending
    if policy_for(existing["state"]).submission == "admitted" or existing["state"] == "reserved":
        # Admission retires a reservation if the boundary changed; leaving a stale
        # one here would strand an ordering fence in front of later normal input.
        return existing
    return None


def vibey_retry_ancestry(conn: Connection, session_id: str, turn_id: str) -> Iterator[str]:
    """Trace both legacy transcript resumes and admitted retry facts, never across Sessions."""
    seen = set()
    while turn_id and turn_id not in seen:
        turn = deliveries.get_turn(conn, turn_id)
        if not turn or turn["session_id"] != session_id or turn["backend"] != "vibey":
            return
        seen.add(turn_id)
        yield turn_id
        initial = deliveries.get_delivery(conn, turn["initial_delivery_id"])
        if not initial:
            return
        payload = deliveries.execution_delivery_payload(conn, initial)
        turn_id = deliveries.vibey_retry_source(payload)


def _carried_inputs(conn: Connection, turn: dict[str, Any]) -> list[dict[str, Any]]:
    """Match live successors by their root, including steers and multiple generations."""
    sid = turn["session_id"]
    queued = conn.execute(select(message_deliveries).where(
        message_deliveries.c.session_id == sid, message_deliveries.c.state == "queued",
    ).order_by(message_deliveries.c.submitted_at, message_deliveries.c.id)).mappings()
    carries = [(dict(row), carry) for row in queued if (carry := deliveries.turn_carry(dict(row)))]
    if not carries:
        return []
    roots = {
        (deliveries.turn_carry(row) or {}).get("original_id", row["id"])
        for ancestor in vibey_retry_ancestry(conn, sid, turn["id"])
        for row in deliveries.deliveries_for_turn(conn, ancestor) if row["state"] == "accepted"
    }
    return [row for row, carry in carries if carry.get("original_id") in roots]


def _retry_inputs(conn: Connection, session_id: str, turn_id: str) -> tuple[list[dict[str, Any]], bool]:
    """Inputs a press would reuse, and whether they are live carried successors."""
    turn = deliveries.get_turn(conn, turn_id)
    if not turn or turn["session_id"] != session_id or turn["state"] != "terminal":
        return [], False
    if turn["terminal_outcome"] == "not_written":
        return _retained_inputs(conn, turn), False
    if turn["backend"] == "vibey" and turn["terminal_outcome"] == "failed":
        carried = _carried_inputs(conn, turn)
        return carried, bool(carried)
    return [], False


def _continuation_input(
    envelope: InputEnvelope, turn: dict[str, Any], notice: dict[str, Any], language: str,
) -> InputEnvelope:
    code = turn.get("claude_exit_code")
    if turn["backend"] == "claude" and type(code) is int:
        cause = f"signal {-code}" if code < 0 else f"exit code {code}"
        reason = f"the Claude Code process ended ({cause})"
    elif turn["backend"] == "vibey":
        # Only Vibey uses the public notice. Claude's line includes advice for the person.
        reason = " ".join(notice["text"].split()).rstrip(".。 ")
        if len(reason) > 300:
            reason = reason[:299] + "…"
    else:
        return replace(envelope, dispatch_text="continue")
    terminal_at = turn.get("terminal_at") or notice["created_at"]
    failed_at = format_harness_time(datetime.fromisoformat(terminal_at.replace("Z", "+00:00")).astimezone())
    retry_at = format_harness_time(datetime.now().astimezone())
    fact = HarnessFact(
        model_text=f"Your previous Turn failed at {failed_at}: {reason}. Retry was requested at {retry_at}.",
        display_key="harness.retried",
    )
    if turn["backend"] == "claude":
        return replace(envelope, dispatch_text=fact.model_text)
    return replace(
        envelope, sender=InputSender("harness", name=RETRY_HARNESS_SOURCE), kind="harness", message_kind="system",
        provenance=replace(envelope.provenance, origin="harness"),
        dispatch_text=fact.model_text, text=fact.display_text(language), content=None,
        metadata={
            **(envelope.metadata or {}), "retry_notice_id": notice["id"],
            deliveries.VIBEY_SOURCE_TURN_METADATA_KEY: turn["id"],
            "scheduled_provenance": {"platform_specific": {"task_trigger_kind": RETRY_HARNESS_SOURCE}},
        },
    )


def reserve_retry(
    conn: Connection,
    *,
    session_id: str,
    notice_id: str,
    envelope: InputEnvelope,
    language: str = "en",
    authorization=None,
) -> dict[str, Any]:
    """Resolve duplicate clicks or reserve one canonical, draft-independent input.

    Retained inputs keep the admission they already recorded; a new retry input
    is admitted through the input admission entry with its binding as the event.
    """
    notice = _notice(conn, session_id, notice_id)
    from storage.project_access_service import manages

    private = _private_retry(conn, notice)
    managed = manages(authorization)
    if private and not managed:
        raise RetryUnavailable('retry_not_available')
    existing = existing_retry(conn, session_id, notice_id, notice=notice)
    if existing is not None:
        return existing

    original, carried = _retry_inputs(conn, session_id, str(notice["metadata"]["turn_id"]))
    turn = _validate_boundary(conn, notice, exclude_ids={row["id"] for row in original})
    if carried:
        delivery_id = original[0]["id"]
    elif original:
        delivery_id = turn["initial_delivery_id"]
    else:
        delivery_id = deliveries.new_delivery_id()
    binding = {
        "kind": FAILURE_RETRY_HISTORY_KIND,
        "notice_id": notice_id,
        "source_turn_id": turn["id"],
        "delivery_ids": [row["id"] for row in original] or [delivery_id],
    }
    if turn.get("claude_native"):
        binding["claude_native"] = turn["claude_native"]
    if private:
        binding['retry_owner_only'] = True
    if managed:
        binding["manages"] = True  # His press also tries an engine again that was given up.
    if carried:
        # The Delivery is already admitted. This is a wake, not a new owner.
        binding["carry_wake"] = True
    if original:
        for row in original:
            event = binding
            # A retained input can itself be an unwritten continuation.
            if native := (retry_binding(row) or {}).get("claude_native"):
                event = {**binding, "claude_native": native}
            saved = deliveries.cas_delivery(
                conn,
                row["id"],
                expected_version=row["version"],
                expected_states=("queued",),
                values={},
                history_event=event,
            )
            if saved is None:
                raise RuntimeError("retry retained input claim lost")
    else:
        retry_input = _continuation_input(envelope, turn, notice, language)
        admit_input(conn, retry_input, delivery_id=delivery_id, history=binding)
    # Patch only the binding. A projected notice can include display-only text
    # and failure_source, and the stored JSON may hold a legacy row's only text.
    conn.execute(
        update(messages)
        .where(messages.c.id == notice_id, messages.c.session_id == notice.get("row_session_id", session_id))
        .values(content_json=func.json_set(
            messages.c.content_json, "$.failure_retry", func.json_object("delivery_id", delivery_id),
        ))
    )
    saved = deliveries.get_delivery(conn, delivery_id)
    assert saved is not None
    return saved


def admission_denial(
    conn: Connection, delivery: dict[str, Any], *, binding: dict[str, Any] | None = None, backend="vibey",
) -> str | None:
    """Recheck before queue admission AND every queue-drain native start."""
    # A previous not-written claim consumes the one-shot admission, not the privacy constraint.
    prior = retry_binding(delivery) or {}
    if prior.get('retry_owner_only') and not prior.get('carry_wake'):
        from storage import turn_speech
        if not turn_speech.keeps_topics(conn, delivery['session_id'], backend):
            return 'retry_not_available'
    # A no-write requeue consumes the first claim, not the continuation's resume target.
    if native := prior.get("claude_native"):
        if conn.scalar(select(agent_sessions.c.native_session_id).where(
            agent_sessions.c.id == delivery["session_id"], agent_sessions.c.agent_backend == "claude",
        )) != native:
            return "retry_stale"
    binding = binding or retry_binding(delivery, unclaimed_only=True)
    if binding is None:
        return None
    try:
        notice = _notice(conn, delivery["session_id"], binding["notice_id"])
        _private_retry(conn, notice)
        if notice["metadata"]["turn_id"] != binding["source_turn_id"]:
            raise RetryUnavailable("retry_stale")
        if (notice["content"].get("failure_retry") or {}).get("delivery_id") not in binding["delivery_ids"]:
            raise RetryUnavailable("retry_stale")
        _validate_boundary(conn, notice, exclude_ids=set(binding["delivery_ids"]))
    except RetryUnavailable as error:
        return error.code
    return None


def workspace_notice_retry_available(
    conn: Connection, notice: dict[str, Any], session_id: str, turn_id: str
) -> bool:
    """Whether a retry of this failed Turn would be accepted now (read-only).

    The same boundary ``reserve_retry`` checks, so the workspace thread offers
    Retry only where pressing it can start one.
    """
    if not notice_retryable({**notice, "metadata": {**(notice.get("metadata") or {}), "turn_id": turn_id}}):
        return False
    # Neither retained pre-write inputs nor matching carries are competing work.
    # A read must never fail on a retry it cannot offer: any refusal is "no Retry".
    try:
        retained, _ = _retry_inputs(conn, session_id, turn_id)
        _validate_boundary(
            conn,
            {"id": notice.get("id"), "session_id": session_id, "metadata": {"turn_id": turn_id}},
            exclude_ids={row["id"] for row in retained},
        )
    except Exception:
        # A failed read is not permission to retry, nor a reason to lose the notices page.
        return False
    # A retained input bound to an Agent Run that has already ended can never
    # start: the start claim retires it (``SessionTurnManager._delivery_agent_runs_can_start``),
    # so a Retry that takes it over would only be retired. Offer none. Read-only
    # here, unlike the claim path's inspection, which may write.
    from storage.background import normalize_run_status
    from storage.models import agent_runs

    for row in retained:
        for run in conn.execute(
            select(agent_runs.c.status, agent_runs.c.cancel_requested).where(agent_runs.c.delivery_id == row["id"])
        ).mappings().all():
            if run["cancel_requested"] or normalize_run_status(run["status"]) not in {"queued", "running"}:
                return False
    return True
