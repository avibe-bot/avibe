"""Run ownership of a quota input. All writes use the Turn/Delivery writer."""
from __future__ import annotations

import logging
import re
from datetime import datetime
from functools import partial
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.engine import Connection

from core.agent_input import format_harness_time
from storage import message_deliveries as store
from storage.optional_step import StepFailed, optional_step
from storage.models import agent_runs, message_deliveries, session_delegations

Row = dict[str, Any]
LIVE = ("queued", "pending", "running", "processing")
MEMBER = "quota-member:"
AUTOMATIC = ("scheduled", "task_run", "watch")

WAITING_PREFIX = (
    "#<{session}> was cut at {cut_at}: the quota of {cause_source} ran out. "
    "It continues by itself when its route is available again{expected}"
)
CANCEL = "\nTo end it instead: `vibe runs cancel {run_id}`."
WAITING = WAITING_PREFIX + "." + CANCEL
EXPECTED = ", expected {reset_at}"
STOPPED = (
    "#<{session}> was stopped{by} while it waited for quota and will not continue. "
    "What it wrote before the cut at {cut_at} is in its record."
)
# Only what the stop recorded: a person's Stop control, or the Session whose
# cancel it was. Anything else leaves the actor out. The stored result names a
# Session; only that Session reads "you".
BY, BY_PERSON, BY_YOU = " by {actor}", "the person", "you"
PERSON, SESSION = "person", "session:"
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def session_actor(session_id: Any) -> str | None:
    sid = str(session_id or "").strip()
    return SESSION + sid if _SESSION_ID.fullmatch(sid) else None


def _by(actor: Any, reader: Any = None) -> str:
    if actor == PERSON:
        return BY.format(actor=BY_PERSON)
    sid = actor[len(SESSION):] if isinstance(actor, str) and actor.startswith(SESSION) else ""
    if not _SESSION_ID.fullmatch(sid):
        return ""
    return BY.format(actor=BY_YOU if reader == sid else f"#<{sid}>")


def stopped_for(run: Row, reader: Any) -> str | None:
    """The stored outcome as the Session that stopped it reads it."""
    metadata = run.get("metadata")
    actor = metadata.get("quota_stopped_by") if isinstance(metadata, dict) else None
    text = run.get("result_text")
    if not isinstance(text, str) or not _by(actor):
        return None
    return text.replace(_by(actor), _by(actor, reader), 1)


def _time(value: str) -> str:
    return format_harness_time(datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone())


def _open(conn: Connection, run: Row) -> bool:
    """Whether whoever gave this work has heard nothing since. A later letter of his stands for the ones before it."""
    if run["source_kind"] != "agent":
        return True
    r, d, pair = agent_runs.c, message_deliveries.c, session_delegations.c
    giver, taker = run["source_actor"], run["session_id"]
    latest = conn.execute(select(pair.run_id, pair.state, r.created_at).join(agent_runs, r.id == pair.run_id).where(
        pair.sender_session_id == giver, pair.recipient_session_id == taker)).first()
    if latest and latest.run_id == run["id"]:
        return latest.state == "open"
    created_at = conn.scalar(select(r.created_at).where(r.id == run["id"]))
    if not created_at or latest and latest.created_at > created_at:
        return False
    # A letter that answers opens no debt, and can hold work all the same: then only a word back tells, one he took in
    # after the work was. What never got through to him told him nothing.
    taken_in = _taken_in(conn, run["id"])
    return not taken_in or conn.scalar(select(r.id).join(message_deliveries, d.id == r.delivery_id).where(
        r.source_kind == "agent", r.session_id == giver, r.source_actor == taker, r.created_at > created_at,
        d.state == "accepted", d.materialized_at > taken_in,
    ).limit(1)) is None


def _taken_in(conn: Connection, run_id: str) -> str | None:
    """When this work was first taken in. A wait gives it another Delivery, which is taken in again at its end."""
    row = conn.execute(select(agent_runs.c.metadata_json, message_deliveries.c.materialized_at).select_from(
        agent_runs.outerjoin(message_deliveries, message_deliveries.c.id == agent_runs.c.delivery_id)).where(agent_runs.c.id == run_id)).one()
    wait = store._json_object(row.metadata_json).get("quota_wait") or {}
    return wait.get("taken_in") or row.materialized_at


def _destination(conn: Connection, run: Row) -> tuple[str | None, Any]:
    from core.scheduled_tasks import ScheduledTaskService

    metadata = store._json_object(run["metadata_json"])
    if metadata.get("no_reply") or not _open(conn, run):
        return None, None
    if run["run_type"] in AUTOMATIC:
        caller, authority = ScheduledTaskService._definition_failure_owner({**run, "metadata": metadata})
    elif run["source_kind"] == "agent":
        caller = run["source_actor"]
        authority = metadata.get("resource_user_context")
    else:
        return None, None
    return (caller if caller != run["session_id"] else None), authority


def _notify(conn: Connection, run: Row, event: str, text: str) -> str | None:
    """Insert-only, not a callback handoff: never arm the parent or answer a pair."""
    from core.scheduled_tasks_models import TaskExecutionRequest, UnresolvableSessionTarget, resolve_session_id_target
    from core.task_execution_store import TaskExecutionStore
    from storage.background import SQLiteBackgroundTaskStore

    caller, authority = _destination(conn, run)
    if not caller:
        return None
    owner = store.get_delivery(conn, run["delivery_id"])
    if owner:
        admitted = store.admitted_authority(owner["snapshot_json"] or store.message_for_delivery(conn, owner))
        if authority is not None and admitted is not None and authority != admitted:
            raise ValueError("quota callback authority mismatch")
        if admitted is not None:
            authority = admitted
    try:
        target = resolve_session_id_target(caller, _serving_conn=conn)
    except UnresolvableSessionTarget:
        return None  # Never redirect a private update to another Session.
    key = f"quota-{event}:{run['id']}"
    metadata = {"quota_event": event, "quota_run_id": run["id"], "no_reply": True, "outcome_only": True}
    if authority is not None:
        metadata["resource_user_context"] = authority
    request = TaskExecutionRequest(
        id=key, request_type="agent_run", source_kind="callback", source_actor=key,
        session_id=caller, session_key=target.session_key.to_key(), session_policy="existing",
        agent_name=target.agent_name, agent_id=target.agent_id, agent_backend=target.agent_backend,
        model=target.model, reasoning_effort=target.reasoning_effort, message=text, prompt=text, metadata=metadata,
    )
    SQLiteBackgroundTaskStore.admit_callback_run(conn, TaskExecutionStore.queued_run_payload(request))
    return key


def stale_wait(conn: Connection, row: Row) -> bool:
    if row["status"] not in LIVE or row["source_kind"] != "callback" or not str(row["source_actor"]).startswith("quota-waiting:"):
        return False
    run = conn.execute(select(agent_runs).where(agent_runs.c.id == row["source_actor"].split(":", 1)[1])).mappings().first()
    return not run or run["status"] not in LIVE or run["cancel_requested"] or not _open(conn, run)


def participants(owner: Row) -> dict[str, str]:
    return {item["delivery"]: item["run"] for event in store._history(owner["delivery_history_json"])["events"]
            if event.get("kind") == "quota_participants" for item in event["members"]}


def group(conn: Connection, owner: Row, *, stopping: bool = False) -> list[Row]:
    """Claim only a complete manifest. Stop can still retire the surviving links."""
    rows = [owner]
    for delivery_id, run_id in participants(owner).items():
        row = owner if delivery_id == owner["id"] else store.get_delivery(conn, delivery_id)
        linked = (row and row["session_id"] == owner["session_id"] and row["state"] == owner["state"]
                  and row["turn_id"] == owner["turn_id"]
                  and (row is owner or (store.turn_carry(row) or {}).get("quota_leader") == owner["id"]))
        attached = store.agent_run_ids_for_delivery(conn, row) if linked else []
        if attached != [run_id]:
            if not stopping:
                return []  # The claim writer retires the leader, which runs Stop below.
            logging.getLogger(__name__).warning("lost quota participant %s for leader %s", delivery_id, owner["id"])
            # Retire a verified orphan, but never a different Run's Delivery.
            if not linked or attached:
                continue
        if row is not owner:
            rows.append(row)
    return rows


def callers(conn: Connection, owner: Row) -> tuple[str, ...]:
    names = {}
    for run_id in participants(owner).values():
        run = conn.execute(select(agent_runs).where(agent_runs.c.id == run_id)).mappings().one()
        if run["status"] not in LIVE or run["cancel_requested"]:
            return ()
        if caller := _destination(conn, run)[0]:
            names[caller] = None
    return tuple(names)


def candidates(conn: Connection, accepted: list[Row]) -> list[Row] | None:
    """All or nothing. Never wake an input its sender already saw fail."""
    runs = []
    for row in accepted:
        run = conn.execute(select(agent_runs).where(agent_runs.c.delivery_id == row["id"])).mappings().one_or_none()
        if not run:
            continue
        metadata = store._json_object(run["metadata_json"])
        if (run["session_id"] != row["session_id"] or run["status"] not in LIVE or run["cancel_requested"]
                or metadata.get("outage_action_summary") or metadata.get("owed_failure_notice")
                or metadata.get("quota_event") or run["callback_status"] == "sent"
                or store._json_object(run["result_payload_json"]).get("deferred_terminal_status")):
            return None
        runs.append(dict(run))
    return runs


def _link_member(conn: Connection, owner: Row, cut: Row) -> Row:
    """An empty ownership row, never another prompt or a separately eligible hold."""
    delivery_id = owner["id"] + "~" + store.new_delivery_id()
    snapshot = store._verified_snapshot(owner) if owner["state"] != "accepted" else {}
    if snapshot:
        snapshot.update(content_text=None, content_json="{}")
    row = store.insert_delivery(
        conn, delivery_id=delivery_id, session_id=owner["session_id"], priority="p3", state="queued",
        now=owner["submitted_at"], snapshot=snapshot, dispatch_text="", dedupe_key=MEMBER + delivery_id,
        history_event={"kind": store.TURN_CARRY_HISTORY_KIND, "quota_wait": True, "wait_for_input": True,
                       "quota_leader": owner["id"], "source_turn_id": cut["turn_id"]},
    )
    if owner["state"] in {"reserved", "queued"}:
        return row
    # A late steer can land after claim, or after even the successor ended.
    # Attach to the actual successor; do not create a second Message or wake.
    c = message_deliveries.c
    position = conn.scalar(select(func.max(c.turn_position)).where(c.turn_id == owner["turn_id"])) + 1
    values = dict(state=owner["state"], turn_id=owner["turn_id"], turn_position=position, turn_role="initial")
    if owner["state"] == "accepted":
        values.update(message_id=owner["message_id"], materialized_at=owner["materialized_at"],
                      snapshot_json=None, dispatch_text=None, turn_role="steer")
    linked = store.cas_delivery(conn, delivery_id, expected_version=row["version"], expected_states=("queued",), values=values)
    if not linked:
        raise RuntimeError("lost late quota member")
    return linked


def transfer(conn: Connection, owner: Row, runs: list[Row], cut: Row) -> None:
    if not runs:
        return
    members = []
    taken = bool(participants(owner))
    for run in runs:
        rid = run["id"]
        delivery = _link_member(conn, owner, cut) if taken else owner
        taken = True
        members.append({"run": rid, "delivery": delivery["id"], "input": run["delivery_id"]})
        metadata = store._json_object(run["metadata_json"])
        prior = metadata.get("quota_wait") or {}
        waiting = prior.get("notice")
        if not waiting and owner["state"] != "accepted":
            reset = cut.get("reset_at")
            waiting = _notify(conn, run, "waiting", WAITING.format(
                session=run["session_id"], cut_at=_time(cut["at"]), run_id=rid,
                cause_source=" ".join(cut["source_label"].splitlines()),
                expected=EXPECTED.format(reset_at=_time(reset)) if reset and store._utc_instant(reset) > store._utc_instant(cut["at"]) else "",
            ))
        store._rebind_runs(conn, [rid], delivery["id"], source_turn_id=cut["turn_id"],
                           quota_wait={"leader": owner["id"], "at": cut["at"], "notice": waiting, "taken_in": _taken_in(conn, rid)})
    if not store.cas_delivery(conn, owner["id"], expected_version=owner["version"], expected_states=(owner["state"],),
                              values={}, history_event={"kind": "quota_participants", "version": 1, "members": members}):
        raise RuntimeError("lost quota group")


def join_late(conn: Connection, owner: Row, row: Row, cut: Row) -> bool:
    try:
        with optional_step(conn):
            runs = candidates(conn, [row])
            if runs is None:
                # A terminal input is never revived through an ordinary carry.
                return True
            if not runs:
                return True
            owner = store.get_delivery(conn, owner["id"])
            seen = set()
            while owner["state"] == "accepted":
                if owner["id"] in seen:
                    raise ValueError("invalid quota successor chain")
                seen.add(owner["id"])
                turn = store.get_turn(conn, owner["turn_id"])
                ending = store._json_object(turn["terminal_evidence_json"]).get("ending") or {}
                if not ending.get("quota_delivery_id"):
                    break
                owner = store.get_delivery(conn, ending["quota_delivery_id"])
                if not owner or owner["session_id"] != row["session_id"] or owner["state"] == "retired":
                    return False
                cut = ending
            transfer(conn, owner, runs, cut)
        return True
    except StepFailed:
        logging.getLogger(__name__).warning("Quota late transfer failed for Turn=%s", cut["turn_id"])
        return False


def stop(conn: Connection, owner: Row, *, inline_return: str | None, stopped_by: str | None = None) -> None:
    """The exact queued group is retired before any ordinary single-Run cancel."""
    for member in group(conn, owner, stopping=True)[1:]:
        if not store.retire_not_written(conn, member["session_id"], member["id"], reason="quota_continuation_stopped"):
            logging.getLogger(__name__).warning("lost quota retirement for member %s", member["id"])
    stop_outcomes(conn, owner, inline_return=inline_return, stopped_by=stopped_by)


def stop_outcomes(
    conn: Connection, owner: Row, *, inline_return: str | None = None, stopped_by: str | None = None,
) -> None:
    from storage.background import _defer_run_ids_updated_from_connection

    now = store.turn_now_iso()
    members = participants(owner)
    for rid in members.values():
        run = conn.execute(select(agent_runs).where(agent_runs.c.id == rid)).mappings().first()
        if (not run or run["session_id"] != owner["session_id"] or run["status"] not in LIVE
                or members.get(run["delivery_id"]) != rid):
            continue
        metadata = store._json_object(run["metadata_json"])
        line = partial(STOPPED.format, session=owner["session_id"], cut_at=_time(metadata["quota_wait"]["at"]))
        outcome = line(by=_by(stopped_by))
        metadata["quota_stopped"] = True
        if _by(stopped_by):
            metadata["quota_stopped_by"] = stopped_by
        if rid == inline_return:
            # The sender's cancel command returns this exact outcome itself.
            metadata["quota_sync_read"] = True
        # Each return is addressed to one caller, so it may say "you".
        callback = None if rid == inline_return else _notify(conn, run, "stopped", line(
            by=_by(stopped_by, _destination(conn, run)[0] if "quota_stopped_by" in metadata else None),
        ))
        conn.execute(update(agent_runs).where(agent_runs.c.id == rid).values(
            status="canceled", cancel_requested=1, cancel_requested_at=now, updated_at=now, completed_at=now,
            result_text=outcome, metadata_json=store._canonical_json(metadata), callback_run_id=callback,
            callback_status="sent" if callback else "skipped",
        ))
        conn.execute(update(session_delegations).where(session_delegations.c.run_id == rid,
            session_delegations.c.state == "open").values(state="answered", updated_at=now))
    _defer_run_ids_updated_from_connection(conn, list(members.values()))


def superseded_return(conn: Connection, run: Row) -> bool:
    """Recheck detached callback observations with their writer lock held."""
    metadata = store._json_object(run["metadata_json"])
    if not metadata.get("quota_wait"):
        return False
    return bool(metadata.get("quota_sync_read") or (
        not metadata.get("quota_stopped") and not metadata.get("no_reply") and not _open(conn, run)
    ))
