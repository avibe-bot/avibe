"""What a Session means to do next, by name (``next`` of its closing slip), kept as its own one-time Tasks.

One Task a plan: it stands in the list of Tasks, survives a restart, waits behind a person like every Task, and is judged
where every waiting message is. It is set by the road of ``vibe task add --at``: the same reader of times, the same rights.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any, Callable, Mapping

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection

#: A plan's own facts in the metadata of its Task: ``name``, ``written_at``, and the message it waits for: ``after`` (its
#: number) and ``where`` (its address as written). ``patient``: it has no time of its own.
PLAN = "plan"
MOST = 20
LONGEST = 4000
#: A plan that only waits for an answer comes back without one, so that none is lost (Product, 2026-12-27).
PATIENCE = timedelta(days=7)
#: So many Turns in a row may begin from its own plans with nothing from outside between them; then one an hour. It
#: slows and never stops, and nothing is dropped (Product, 2026-12-27).
IN_A_ROW, THEN_EVERY = 5, timedelta(hours=1)


class NotKept(ValueError):
    """Why a plan was not started, in words for the Session that wrote it."""


def standing(conn: Connection, session_id: str) -> dict[str, dict[str, Any]]:
    """The plans of a Session that have not come yet, by name."""
    plans = {}
    for row in conn.execute(sql(
        "SELECT id, run_at, timezone, coalesce(message, prompt) AS message, metadata_json FROM run_definitions "
        "WHERE session_id = :sid AND definition_type = 'scheduled' AND enabled = 1 AND deleted_at IS NULL AND retired_at IS NULL "
        f"AND json_type(metadata_json, '$.{PLAN}') = 'object' ORDER BY run_at, id"), {"sid": session_id}).mappings():
        facts = json.loads(row["metadata_json"])[PLAN]
        plans[str(facts.get("name"))] = {**facts, "id": row["id"], "run_at": row["run_at"], "message": row["message"]}
    return plans


def checked(conn: Connection, session_id: str, name: str, plan: Mapping[str, Any], old: Mapping[str, Any] | None,
            read_time: Callable[[str], str], now: datetime) -> dict[str, Any]:
    """The words, the time and the message a plan waits for. A name given again keeps what it does not say anew."""
    message = plan.get("message", (old or {}).get("message"))
    if not isinstance(message, str) or not message.strip():
        raise NotKept("it has no message")
    if len(message) > LONGEST:
        raise NotKept(f"its message is longer than {LONGEST} characters")
    if len(name) > 80:
        raise NotKept("its name is longer than 80 characters")
    at, after = plan.get("at"), plan.get("after")
    if old and at is None and after is None:
        return {**{key: old[key] for key in ("after", "where", "patient") if old.get(key)}, "message": message, "at": old["run_at"]}
    waits = {} if after is None else {"after": _waits_for(conn, session_id, after), "where": after.strip()}
    if at is None and not waits:
        raise NotKept("it has neither a time nor a message to wait for")
    if at is None:
        return {"message": message, "at": (now + PATIENCE).isoformat(timespec="seconds"), **waits, "patient": True}
    try:
        run_at = read_time(at) if isinstance(at, str) else None
    except ValueError:
        run_at = None
    if run_at is None:
        raise NotKept(f"{json.dumps(at, ensure_ascii=False)[:60]} is no time I can read; write it like 2026-03-31T09:00+08:00")
    if datetime.fromisoformat(run_at) <= now:
        raise NotKept("its time has passed")
    return {"message": message, "at": run_at, **waits}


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


def keep(engine: Any, session_id: str, plans: Mapping[str, Any], *, read_time: Callable[[str], str],
         add: Callable[..., None], remove: Callable[[str], None], now: datetime | None = None) -> list[str]:
    """Set, change and drop plans as the slip says; what was not kept comes back as lines for the next input.

    ``add`` and ``remove`` are the commands. Each plan stands for itself.
    """
    now = now or datetime.now(timezone.utc)
    told = []
    for name, plan in plans.items():
        with engine.connect() as conn:
            old = standing(conn, session_id)
            if plan is None:
                if name in old:
                    remove(old[name]["id"])
                continue
            try:
                if name not in old and len(old) >= MOST:
                    raise NotKept(f"you have {MOST} plans already; drop one with null")
                new = checked(conn, session_id, name, plan, old.get(name), read_time, now)
            except NotKept as why:
                told.append(f'Your plan "{name[:80]}" was not kept: {why}.')
                continue
        facts = {"name": name, "written_at": now.isoformat(timespec="seconds"), **{
            key: new[key] for key in ("after", "where", "patient") if new.get(key)}}
        add(name=name, message=new["message"], at=new["at"], plan=facts)
        if name in old:
            remove(old[name]["id"])
    return told


def answered(conn: Connection, session_id: str, delivery_ids: list[str]) -> list[dict[str, Any]]:
    """The plans whose message is answered by one of these inputs: by its number, or by a person's words in that room."""
    waiting = {plan["after"]: plan for plan in standing(conn, session_id).values() if plan.get("after")}
    if not waiting or not delivery_ids:
        return []
    ids = json.dumps(delivery_ids)
    numbers = set(conn.execute(sql(
        "SELECT a.answers FROM json_each(:ids) d JOIN agent_runs r ON r.delivery_id = d.value "
        "JOIN agent_messages a ON a.run_id = r.id WHERE a.receiver_session_id = :sid AND a.answers IS NOT NULL"),
        {"ids": ids, "sid": session_id}).scalars())
    rooms = set(conn.execute(sql(
        "SELECT coalesce(m.room_id, m.session_id) FROM json_each(:ids) d JOIN message_deliveries m ON m.id = d.value "
        "WHERE coalesce(json_extract(m.snapshot_json, '$.author'), (SELECT author FROM messages WHERE id = m.message_id)) = 'user'"),
        {"ids": ids}).scalars())
    for number in waiting:
        where = conn.execute(sql(
            "SELECT receiver_session_id FROM agent_messages WHERE number = :n AND held_state = 'room'"), {"n": number}).scalar()
        if where in rooms:
            numbers.add(number)
    return [plan for number, plan in waiting.items() if number in numbers]


def held_until(conn: Connection, session_id: str, now: datetime) -> datetime | None:
    """When the next plan may begin a Turn, if this one came too soon behind its likes."""
    turns = conn.execute(sql(
        "SELECT t.created_at, "
        "EXISTS (SELECT 1 FROM agent_runs r JOIN run_definitions f ON f.id = r.definition_id WHERE r.delivery_id = t.initial_delivery_id "
        f"        AND json_type(f.metadata_json, '$.{PLAN}') = 'object') AS own, "
        "EXISTS (SELECT 1 FROM message_deliveries d WHERE d.turn_id = t.id AND d.id != t.initial_delivery_id) AS joined "
        "FROM session_turns t WHERE t.session_id = :sid ORDER BY t.created_at DESC, t.id DESC LIMIT :row"),
        {"sid": session_id, "row": IN_A_ROW}).all()
    if len(turns) < IN_A_ROW or not all(turn.own and not turn.joined for turn in turns):
        return None
    free = datetime.fromisoformat(turns[0].created_at.replace("Z", "+00:00")) + THEN_EVERY
    return free if free > now else None


def hold(engine: Any, session_id: str, task_id: str, run_at: str, now: datetime | None = None) -> bool:
    """Put a plan off that is due. False when nothing holds it, or when it is no longer the one that was due."""
    now = now or datetime.now(timezone.utc)
    with engine.begin() as conn:
        until = held_until(conn, session_id, now)
        return until is not None and conn.execute(sql(
            f"UPDATE run_definitions SET run_at = :until, updated_at = :now, metadata_json = json_set(metadata_json, '$.{PLAN}.held', :clock) "
            f"WHERE id = :id AND run_at = :due AND deleted_at IS NULL AND retired_at IS NULL AND json_type(metadata_json, '$.{PLAN}') = 'object'"
        ), {"until": until.isoformat(timespec="seconds"), "now": now.isoformat(), "id": task_id, "due": run_at,
            "clock": f"held until {until.astimezone():%H:%M}"}).rowcount == 1


def shown(plan: Mapping[str, Any], *, zone: Any = None) -> str:
    """For the environment: names and times only, never the words of a plan."""
    after = f'after {plan.get("where") or plan["after"]}' if plan.get("after") else ""
    at = "" if plan.get("patient") else datetime.fromisoformat(plan["run_at"]).astimezone(zone).strftime("%m-%d %H:%M")
    return " ".join(part for part in (json.dumps(plan["name"], ensure_ascii=False), at, after and (f"or {after}" if at else after)) if part)


def header(plan: Mapping[str, Any], *, came: str = "", zone: Any = None) -> str:
    """The first line of a plan that comes back: its Session's own words, and nobody's consent."""
    written = datetime.fromisoformat(plan["written_at"]).astimezone(zone).strftime("%m-%d %H:%M")
    return f"[Next, written by you {written}{f'; {came}' if came else ''}]"


def before(conn: Connection, session_id: str, delivery_ids: list[str]) -> list[str]:
    """The words of each plan that one of these inputs answers, to stand before it."""
    return [f"{header(plan)}\n{plan['message']}\n" for plan in answered(conn, session_id, delivery_ids)]


def done(conn: Connection, session_id: str, delivery_ids: list[str]) -> None:
    """In the very transaction that takes the answer into a Turn, so that neither is lost without the other."""
    for plan in answered(conn, session_id, delivery_ids):
        conn.execute(sql("UPDATE run_definitions SET deleted_at = :now WHERE id = :id AND deleted_at IS NULL"),
                     {"now": datetime.now(timezone.utc).isoformat(), "id": plan["id"]})
