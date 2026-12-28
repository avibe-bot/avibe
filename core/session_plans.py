"""What a Session means to do next, by name (``next`` of its closing slip), kept as its own one-time Tasks.

One Task a plan: it stands in the list of Tasks, survives a restart, waits behind a person like every Task, and is judged
where every waiting message is. It is set by the road of ``vibe task add --at``: the same reader of times, the same rights.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import islice
import json
import logging
from typing import Any, Callable, Iterator, Mapping

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection

from storage.delivery_states import DELIVERY_STATE_MATRIX
from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY

logger = logging.getLogger(__name__)

#: A plan's own facts in the metadata of its Task: ``name``, ``written_at``, ``writer`` (only where somebody else changed
#: the words; None at a terminal), and the message it waits for: ``after`` (its number) and ``where`` (its address as
#: written). ``patient``: it has no time of its own.
PLAN = "plan"
MOST = 20
LONGEST = 4000
#: A plan that only waits for an answer comes back without one, so that none is lost (Product, 2026-12-27).
PATIENCE = timedelta(days=7)
#: So long a plan that has come still gives its message to one of the same name.
JUST_COME = timedelta(days=1)
#: So many Turns in a row may begin from its own plans with nothing from outside between them; then one an hour. It
#: slows and never stops, and nothing is dropped (Product, 2026-12-27).
IN_A_ROW, THEN_EVERY = 5, timedelta(hours=1)


@contextmanager
def aside(conn: Connection, session_id: str) -> Iterator[None]:
    """For what goes along in somebody else's transaction: a fault in here is undone and logged, and that one goes on."""
    try:
        with conn.begin_nested():
            yield
    except Exception:
        if not conn.connection.driver_connection.in_transaction:
            raise  # SQLite has rolled back everything, the other's part too.
        logger.warning("The plans of Session=%s were left as they stand", session_id, exc_info=True)


class NotKept(ValueError):
    """Why a plan was not started, in words for the Session that wrote it."""


def standing(conn: Connection, session_id: str) -> dict[str, dict[str, Any]]:
    """The plans of a Session that have not come yet, by name."""
    plans = {}
    for row in conn.execute(sql(
        "SELECT id, run_at, coalesce(message, prompt) AS message, metadata_json FROM run_definitions "
        "WHERE session_id = :sid AND definition_type = 'scheduled' AND enabled = 1 AND deleted_at IS NULL AND retired_at IS NULL "
        f"AND json_type(metadata_json, '$.{PLAN}') = 'object' ORDER BY run_at, id"), {"sid": session_id}).mappings():
        metadata = json.loads(row["metadata_json"])
        plans[str(metadata[PLAN].get("name"))] = {
            **metadata[PLAN], "id": row["id"], "run_at": row["run_at"], "message": row["message"],
            "of": metadata.get(RESOURCE_USER_CONTEXT_METADATA_KEY)}
    return plans


def _last_words(conn: Connection, session_id: str, name: str, now: datetime) -> str | None:
    """What the plan of that name said that has just come. The prompt says that a plan named again keeps its message, and the
    usual moment to put one off is when it has come. What ended last under this name counts: one that was dropped says nothing.
    """
    row = conn.execute(sql(" UNION ALL ".join(
        f"SELECT coalesce(message, prompt) AS message, metadata_json, deleted_at, {ended} AS ended FROM run_definitions "
        f"WHERE session_id = :sid AND enabled IN (0, 1) AND {which} >= :since AND +definition_type = 'scheduled' "
        f"AND json_extract(metadata_json, '$.{PLAN}.name') = :name" for ended, which in (("retired_at", "deleted_at IS NULL AND retired_at"), ("deleted_at", "deleted_at"))
    ) + " ORDER BY ended DESC LIMIT 1"), {"sid": session_id, "name": name, "since": (now - JUST_COME).isoformat()}).mappings().first()
    if row is None or row["deleted_at"] or not _for_any_turn({"of": json.loads(row["metadata_json"]).get(RESOURCE_USER_CONTEXT_METADATA_KEY)}):
        return None
    return row["message"]


def checked(conn: Connection, session_id: str, name: str, plan: Mapping[str, Any], old: Mapping[str, Any] | None,
            read_time: Callable[[str], str], now: datetime) -> dict[str, Any]:
    """The words, the time and the message a plan waits for. Named again it keeps each of them that is not said anew.

    With a time beside it, a message it cannot wait for (``unmet``) is no reason to lose the time.
    """
    old = old or {}
    message = plan["message"] if "message" in plan else old["message"] if old else _last_words(conn, session_id, name, now)
    if not isinstance(message, str) or not message.strip():
        raise NotKept("it has no message")
    if len(message) > LONGEST:
        raise NotKept(f"its message is longer than {LONGEST} characters")
    if len(name) > 80:
        raise NotKept("its name is longer than 80 characters")
    waits = {key: old[key] for key in ("after", "where") if old.get(key)}
    if "after" in plan:
        try:
            waits = {} if plan["after"] is None else {"after": _waits_for(conn, session_id, plan["after"]), "where": plan["after"].strip()}
        except NotKept as why:
            if plan.get("at") is None:
                raise
            waits["unmet"] = str(why)
    new = {"message": message, **waits}
    if (at := plan.get("at")) is not None:
        return {**new, "at": _time(at, read_time, now)}
    if "at" not in plan and old and not old.get("patient"):
        return {**new, "at": old["run_at"], **({"held": old["held"]} if old.get("held") else {})}
    if not waits:
        raise NotKept("it has neither a time nor a message to wait for")
    kept = old.get("patient") and waits["after"] == old.get("after")
    return {**new, "at": old["run_at"] if kept else (now + PATIENCE).isoformat(timespec="seconds"), "patient": True}


def _time(at: Any, read_time: Callable[[str], str], now: datetime) -> str:
    try:
        run_at = read_time(at) if isinstance(at, str) else None
    except (ValueError, OverflowError):
        run_at = None
    if run_at is None:
        raise NotKept(f"{json.dumps(at, ensure_ascii=False)[:60]} is no time I can read; write it like 2026-03-31T09:00+08:00")
    if datetime.fromisoformat(run_at) <= now:
        raise NotKept("its time has passed")
    return run_at


def _waits_for(conn: Connection, session_id: str, after: Any) -> int:
    from core.send_address import AddressError, parse_address

    try:
        number = parse_address(after).answers if isinstance(after, str) else None
    except AddressError:
        number = None
    own = number is not None and conn.execute(sql(
        "SELECT 1 FROM agent_messages WHERE number = :n AND sender_session_id = :sid"), {"n": number, "sid": session_id}).first()
    if not own:
        raise NotKept(f"{json.dumps(after, ensure_ascii=False)[:60]} is no message you have sent")
    return number


def keep(engine: Any, session_id: str, turn_id: str, plans: Mapping[str, Any], *, read_time: Callable[[str], str],
         add: Callable[..., None], change: Callable[..., None], remove: Callable[[str], None], now: datetime | None = None) -> list[str]:
    """Set, change and drop plans as the slip says; what was not kept comes back as lines for the next input.

    ``add``, ``change`` and ``remove`` are the commands: a plan that is changed stays the same Task, so there is never a
    second one beside it. Each plan stands for itself.
    """
    now = now or datetime.now(timezone.utc)
    told = []
    with engine.connect() as conn:
        # A Turn that ends again after a restart finds what it has done, whatever became of it. Only what was written
        # since it began is looked at, by the index on that time (the plus keeps the one on the Session out).
        done = set(conn.execute(sql(
            f"SELECT json_extract(metadata_json, '$.{PLAN}.name') FROM run_definitions "
            "WHERE updated_at >= (SELECT created_at FROM session_turns WHERE id = :turn) AND +session_id = :sid "
            f"AND json_extract(metadata_json, '$.{PLAN}.turn') = :turn"), {"sid": session_id, "turn": turn_id}).scalars())
    for name, plan in islice(plans.items(), 2 * MOST):
        if name in done:
            continue
        try:
            with engine.connect() as conn:
                old = standing(conn, session_id)
                if plan is not None:
                    if name not in old and len(old) >= MOST:
                        raise NotKept(f"you have {MOST} plans already; drop one with null")
                    new = checked(conn, session_id, name, plan, old.get(name), read_time, now)
            if plan is None:
                if name in old:
                    remove(old[name]["id"])
                continue
            facts = {"name": name, "turn": turn_id, "written_at": now.isoformat(timespec="seconds"), **{
                key: new[key] for key in ("after", "where", "patient", "held") if new.get(key)}}
            if name in old:
                change(task_id=old[name]["id"], message=new["message"], at=new["at"], plan=facts)
            else:
                add(name=name, message=new["message"], at=new["at"], plan=facts)
            if unmet := new.get("unmet"):
                told.append(f'Your plan "{name[:80]}" has its new time. Its "after" was left out: {unmet}.')
        except Exception as why:
            if not isinstance(why, ValueError):  # Not one of ours, nor a refusal of the command.
                logger.warning("A plan of Session=%s was not kept", session_id, exc_info=True)
                why = "Avibe could not write it"
            told.append(f'Your plan "{name[:80]}" was not kept: {str(why).rstrip(".")}.')
    if len(plans) > 2 * MOST:
        told.append(f"Of your {len(plans)} plans only the first {2 * MOST} were read.")
    return told


def _answered(conn: Connection, session_id: str, delivery_ids: list[str]) -> list[dict[str, Any]]:
    """The plans whose message one of these inputs answers: by its number, or by what a person says in that room after it."""
    waiting = [plan for plan in standing(conn, session_id).values() if plan.get("after")]
    if not waiting or not delivery_ids:
        return []
    values = {"ids": json.dumps(delivery_ids), "sid": session_id, "waiting": json.dumps([plan["after"] for plan in waiting])}
    # From the few inputs on, never from all the Session ever got.
    found = set(conn.execute(sql(
        "SELECT a.answers FROM json_each(:ids) d CROSS JOIN agent_runs r ON r.delivery_id = d.value "
        "CROSS JOIN agent_messages a ON a.run_id = r.id WHERE a.receiver_session_id = :sid AND a.answers IS NOT NULL"), values).scalars())
    found.update(conn.execute(sql(
        "SELECT a.number FROM json_each(:waiting) w CROSS JOIN agent_messages a ON a.number = w.value AND a.held_state = 'room' "
        "CROSS JOIN json_each(:ids) d CROSS JOIN message_deliveries m ON m.id = d.value AND coalesce(m.room_id, m.session_id) = a.receiver_session_id "
        # The time of an input often has whole seconds only.
        "WHERE CASE WHEN instr(m.submitted_at, '.') THEN rtrim(substr(m.submitted_at, 1, 26), 'Z') >= rtrim(substr(a.created_at, 1, 26), 'Z') "
        " ELSE substr(m.submitted_at, 1, 19) >= substr(a.created_at, 1, 19) END "
        "AND coalesce(json_extract(m.snapshot_json, '$.author'), (SELECT author FROM messages WHERE id = m.message_id)) = 'user'"), values).scalars())
    return [plan for plan in waiting if plan["after"] in found]


def _for_any_turn(plan: Mapping[str, Any]) -> bool:
    """A plan from the Turn of somebody with less rights than the owner is not told in another's Turn."""
    return plan["of"] is None or plan["of"].get("vibe_instance_role") == "owner"


def before(conn: Connection, session_id: str, delivery_ids: list[str], *, message_id: str | None = None, accepted_by: str | None = None,
           zone: Any = None) -> list[str]:
    """The words of each plan that one of these inputs answers, to stand before it. Only a look: ``take_over`` decides.

    What a Turn has ``accepted_by`` now as a message has those it took over, also when it is read again after a restart,
    and gets no new ones. None of them ended before that Turn began, which bounds the search.
    """
    if accepted_by is None:
        plans = [plan for plan in _answered(conn, session_id, delivery_ids) if _for_any_turn(plan)]
    else:
        plans = [{**json.loads(metadata)[PLAN], "message": message} for message, metadata in conn.execute(sql(
            "SELECT coalesce(message, prompt), metadata_json FROM run_definitions WHERE session_id = :sid AND enabled = 0 "
            "AND deleted_at IS NULL AND retired_at >= (SELECT created_at FROM session_turns WHERE id = :turn) "
            f"AND json_extract(metadata_json, '$.{PLAN}.came_with') = :message ORDER BY run_at, id"),
            {"sid": session_id, "message": message_id, "turn": accepted_by}).all()]
    return [f"{header(plan, zone=zone)}\n{plan['message']}\n" for plan in plans]


def take_over(conn: Connection, session_id: str, delivery_ids: list[str], message_id: str) -> None:
    """In the very transaction that accepts these inputs as one message: the plan has come with it, and the clock finds none.

    One that is not told in this Turn comes now, as its own Task, with its own rights.
    """
    now = datetime.now(timezone.utc).isoformat()
    for plan in _answered(conn, session_id, delivery_ids):
        change = ("enabled = 0, retired_at = :now, retirement_reason = 'schedule_consumed', "
                  f"metadata_json = json_set(metadata_json, '$.{PLAN}.came_with', :message)") if _for_any_turn(plan) else (
                  f"run_at = :now, metadata_json = json_set(json_remove(metadata_json, '$.{PLAN}.patient', '$.{PLAN}.after'), "
                  f"'$.{PLAN}.came', 'the answer came')")
        conn.execute(sql(f"UPDATE run_definitions SET updated_at = :now, {change} WHERE id = :id"), {"id": plan["id"], "now": now, "message": message_id})


#: A Run that is a plan of its Session. ``r`` is the Run.
_OWN = ("EXISTS (SELECT 1 FROM run_definitions f WHERE f.id = r.definition_id "
        f"AND json_type(f.metadata_json, '$.{PLAN}') = 'object')")


def held_until(conn: Connection, session_id: str, now: datetime) -> datetime | None:
    """When the next plan may begin a Turn, if this one came too soon behind its likes: those that wait to begin count too."""
    waiting = conn.execute(sql(
        "SELECT count(*) FROM agent_runs r WHERE r.session_id = :sid AND r.status IN ('queued', 'pending', 'running') "
        f"AND r.definition_id IS NOT NULL AND {_OWN} "
        "AND NOT EXISTS (SELECT 1 FROM message_deliveries d WHERE d.id = r.delivery_id AND d.turn_id IS NOT NULL)"), {"sid": session_id}).scalar()
    turns = conn.execute(sql(
        "SELECT t.created_at, "
        f"EXISTS (SELECT 1 FROM agent_runs r WHERE r.delivery_id = t.initial_delivery_id AND {_OWN}) AS own, "
        "EXISTS (SELECT 1 FROM message_deliveries d WHERE d.turn_id = t.id AND d.id != t.initial_delivery_id "
        f"        AND NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.delivery_id = d.id AND {_OWN})) AS joined "
        "FROM session_turns t WHERE t.session_id = :sid ORDER BY t.created_at DESC, t.id DESC LIMIT :row"),
        {"sid": session_id, "row": max(0, IN_A_ROW - waiting)}).all()
    if waiting + len(turns) < IN_A_ROW or not all(turn.own and not turn.joined for turn in turns):
        return None
    last = now if waiting else datetime.fromisoformat(turns[0].created_at.replace("Z", "+00:00"))
    # Turns from the future are from before the clock was set back: they hold nothing.
    return last + THEN_EVERY if last <= now < last + THEN_EVERY else None


def put_off(conn: Connection, session_id: str, task_id: str, now: datetime | None = None) -> bool:
    """Whether a plan that is due comes later, decided in the transaction that would queue it.

    It waits while the answer it wants is on its way to a Turn, which then takes it over; and it waits behind its likes. An
    answer that has not moved for a day, however old it is, waits for a person and holds nothing. Its claim moves it.
    """
    now = now or datetime.now(timezone.utc)
    coming = conn.execute(sql(
        "SELECT id FROM message_deliveries WHERE session_id = :sid AND state IN (SELECT value FROM json_each(:states)) AND updated_at >= :since"),
        {"sid": session_id, "since": (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S"), "states": json.dumps([state for state, policy in DELIVERY_STATE_MATRIX.items() if policy.ordering != "terminal"])}).scalars().all()
    if any(plan["id"] == task_id for plan in _answered(conn, session_id, coming)):
        until, clock = now + timedelta(minutes=1), None
    elif until := held_until(conn, session_id, now):
        clock = f"held until {until.astimezone():%H:%M}"
    else:
        return False
    until = until.replace(microsecond=0) + timedelta(seconds=bool(until.microsecond))
    conn.execute(sql(
        f"UPDATE run_definitions SET run_at = :until, updated_at = :now, metadata_json = CASE WHEN :clock IS NULL THEN metadata_json "
        f"ELSE json_set(metadata_json, '$.{PLAN}.held', :clock) END WHERE id = :id"
    ), {"until": until.isoformat(), "now": now.isoformat(), "id": task_id, "clock": clock})
    return True


def reworded(metadata: dict[str, Any], session_id: str | None, *, by: str | None, slip: bool = False) -> None:
    """Whose words a Task has now, for the line it comes back under (``storage.harness_delivery.whose_note``). ``by``: None
    at a terminal, which can be the user himself.

    A plan stays one whoever changes its words, or it would come late and be made a second time. Its header names who
    wrote them (``header``). ``slip``: the Session's closing slip named it again and has said all this itself.
    """
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    metadata["words"] = {"by": by, "at": at}
    if slip or not metadata.get(PLAN):
        return
    metadata[PLAN] = {**{key: value for key, value in metadata[PLAN].items() if key != "writer"}, "written_at": at,
                      **({} if by and by == session_id else {"writer": by})}


def shown(plan: Mapping[str, Any], *, zone: Any = None) -> str:
    """For the environment: names and times only, never the words of a plan."""
    after = f'after {plan.get("where") or plan["after"]}' if plan.get("after") else ""
    at = "" if plan.get("patient") else datetime.fromisoformat(plan["run_at"]).astimezone(zone).strftime("%m-%d %H:%M")
    return " ".join(part for part in (json.dumps(plan["name"], ensure_ascii=False), at, after and (f"or {after}" if at else after)) if part)


def header(plan: Mapping[str, Any], *, came: str = "", zone: Any = None) -> str:
    """The first line of a plan that comes back: whose words they are. A Session's are nobody's consent."""
    from storage.rooms import address_of

    written = datetime.fromisoformat(plan["written_at"]).astimezone(zone).strftime("%m-%d %H:%M")
    writer = plan.get("writer", "you")
    # At a terminal it can have been the user himself, so nothing is said about him.
    whose = f"written by {writer if writer == 'you' else address_of(writer)} {written}, not by the user" if writer else f"changed at a terminal {written}"
    return f"[Next, {whose}{f', {came}' if came else ''}]"


def alone(plan: Mapping[str, Any], *, zone: Any = None) -> str:
    """The same for one that comes by its own Task: why it comes now, where that is not its time."""
    return header(plan, zone=zone, came=", ".join(filter(None, (
        "no answer came" if plan.get("patient") else "", plan.get("came"), plan.get("held")))))
