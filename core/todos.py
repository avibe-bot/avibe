"""The partner's half of the user's to-do list: what it strikes and words anew, and what it hears of what he does there.

A to-do is a row beside a message (``storage.message_todos``), n=0 the partner's own (``vibe send --todo``), from 1 on the
user's. It hears of his changes by the one teller there is (``core.reactions``): that he struck its own at once, all else with
his next words in that chat. An input in which he answers one says so, as long as it is not struck. Nothing else ever reminds it.
"""
from __future__ import annotations

import logging
import re

from sqlalchemy.engine import Connection

from storage import matters, message_reactions, message_todos, todo_telling
from storage.room_numbers import number_for
from storage.rooms import Place, address_of

LINE_LIMIT = 200
URGENT, NO_RUSH = "urgent", "later"
_HURRY = {URGENT: "urgent", NO_RUSH: "no rush", "": "neither urgent nor no rush"}


def one_line(text: str) -> str:
    return " ".join(text.split())


def named(chat: str, number: int | None, n: int, *, conn=None) -> str:
    """product/50414 is the partner's, product/50414-1 the first one the user put on that message."""
    return address_of(chat, conn=conn) + (f"/{number}" if number else "") + (f"-{n}" if n else "")


def state(todo: dict | None, n: int) -> str | None:
    """What the partner may believe of it: that it stands, how much of a hurry it has, that its own was struck."""
    if not todo or todo["state"] == "gone" or (n and todo["state"] == "struck"):
        return None
    return "struck" if todo["state"] == "struck" else f"waits/{todo.get('hurry') or ''}"


def changed(conn: Connection, where: Place, chat: str, message_id: str, n: int, before: str | None, who: str, speaker: dict | None) -> bool:
    """A person has changed this to-do, which was ``before``. In his transaction, after the change."""
    from core import reactions

    key = todo_telling.key(n)
    now = state(message_todos.of(conn, message_id, n), n)
    known = {} if todo_telling.held(conn, message_id, key) else {"emoji": before, "heard": before}
    # That its own was struck lets it stop waiting, or go on; so does that it stands again, where it believes that it was struck.
    # The rest can wait for his words.
    return reactions.put(conn, where, chat, message_id, key, now, speaker=speaker, words={**known, "who": who},
                         quiet=lambda believed: n > 0 or "struck" not in (now, believed))


def line(conn: Connection, chat: str, row: dict, n: int, now: str | None, heard: str | None) -> str:
    """One fact above an input. ``heard``: what the partner believes so far."""
    number = number_for(conn, chat, row["id"])
    todo = message_todos.of(conn, row["id"], n) or {}
    it, words = named(chat, number, n, conn=conn), f': "{_quoted(todo.get("line"))}"' if todo.get("line") else ""
    if now in ("ended", "goes on"):  # ``core.topic_ending``
        return f"The user {'ended the topic' if now == 'ended' else 'wants to go on with the topic'} {named(row['session_id'], None, 0, conn=conn)}."
    if now in ("struck", None):
        return f"The user struck {'their' if n else 'your'} to-do {it}{words}."
    hurry = now.partition("/")[2]
    how = f" ({_HURRY[hurry]})" if hurry in (URGENT, NO_RUSH) else ""
    if heard == "struck":
        return f"The user put your to-do {it} back on their list{how}."
    if heard is not None:
        return f"The user marked the to-do {it} as {_HURRY.get(hurry, hurry)}."
    whose = ("your" if row["author"] == "agent" else "the user's") + " message " + named(chat, number, 0, conn=conn)
    what = f'"{_quoted(todo["words"]["text"])}" in {whose}' if todo.get("words") else whose
    return (f"The user put {what} on their to-do list, as {it}{how}. "
            f"Settled: `vibe send --done {it}`, why on stdin. A clearer line: `vibe send --edit {it} --todo '...'`.")


def _quoted(text: str) -> str:
    return str(text or "").replace('"', "'")


def answers(conn: Connection, delivery_ids: list[str]) -> tuple[str, ...]:
    """The lines above an input in which he answers to-dos of the partner that still stand."""
    lines = []
    for message_id in message_todos.answered_in(conn, delivery_ids):
        todo = message_todos.of(conn, message_id, 0)
        it = named(todo["room"], number_for(conn, todo["room"], message_id), 0, conn=conn)
        lines.append(f"[This answers your to-do {it}, which stands until you strike it: `vibe send --done {it}`, why on stdin. "
                     f"Not settled yet: ask on with `vibe send {it} --todo '...'`.]")
    return tuple(lines)


def put_with(conn: Connection, room: str, row: dict, parent: str | None, todo: dict) -> int | None:
    """The message the partner has just said is a to-do. One of its own that it names and that is not struck gives way: its number."""
    from core import reactions

    message_id = row["id"]
    if "ends" in todo:
        from core.topic_ending import mark

        message_todos.put(conn, room, message_id, 0, by=message_reactions.AGENT, line=todo["line"], ends_topic=True, note=todo["ends"])
        row["content"] = {**(row.get("content") or {}), "end_topic": mark(conn, message_id, {"why": todo["ends"]})}
        return None
    old = message_todos.of(conn, parent, 0) if parent else None
    old = old if old and old["state"] in ("waits", "answered") else None
    # Without a word about it, what the user has said of the hurry holds.
    message_todos.put(conn, room, message_id, 0, by=message_reactions.AGENT, line=todo["line"], hurry=todo["hurry"] or (old or {}).get("hurry"))
    if not old:
        return None
    message_todos.strike(conn, parent, 0, by="moved")
    reactions.forget(conn, room, parent, todo_telling.key(0))
    number = number_for(conn, room, parent)
    if number and (now := number_for(conn, room, message_id)):
        with matters.aside(conn, room):
            matters.moved(conn, number, now)
    return number


def _refused(code: str, **fields) -> dict:
    return {"ok": False, "code": code, **fields}


def _locked(conn: Connection, sid: str, args) -> dict:
    from core import reactions
    from core.send_address import AddressError, parse_todo
    from core.speech import stopped
    from core.vibe_agents import VibeAgentAccessError
    from storage import message_deliveries
    from storage.rooms import as_called, person_of, spoken_in
    from storage.turn_speech import in_web_chat
    from storage.workbench_sessions_service import is_session_archived, require_session_turn_authority
    from vibe.authorization import InstanceAuthorizationError, default_authorization_context, require_instance_role

    authority = default_authorization_context()
    try:
        require_instance_role(authority, "member")
        # Also in a chat whose final message is still its answer: the user marks messages there, and only this settles them.
        if not in_web_chat(conn, sid) or is_session_archived(conn, sid):
            return _refused("no_todo")
        require_session_turn_authority(conn, sid, authorization_context=authority)
    except (LookupError, InstanceAuthorizationError, VibeAgentAccessError):
        return _refused("not_owner")
    try:
        address, n = parse_todo(args.ref)
    except AddressError:
        return _refused("invalid_request")
    chat = spoken_in(sid, as_called(conn, sid, address.name), conn=conn)
    if not chat or (chat != sid and person_of(conn, chat) != sid):
        return _refused("no_todo")
    turn = message_deliveries.active_turn(conn, sid)
    if not turn or turn["state"] != "active":
        return _refused("not_running")
    if stopped(conn, turn):
        return _refused("stopped")
    mid = conn.exec_driver_sql("SELECT room_message_id FROM agent_messages WHERE number=? AND receiver_session_id=? AND held_state='room'",
                               (address.answers, chat)).scalar_one_or_none()
    todo = message_todos.of(conn, mid, n) if mid else None
    if not todo or todo["state"] == "gone":
        return _refused("no_todo")
    if args.room_command == "strike":
        done = message_todos.strike(conn, mid, n, by=message_reactions.AGENT, why=args.text.strip())
        if done:
            reactions.forget(conn, chat, mid, todo_telling.key(n))
        return {"ok": True, "changed": done, "line": todo["line"], "room": chat}
    if todo["state"] == "struck":
        return _refused("no_todo")
    if todo["kind"] == "ending":
        return _refused("holds_a_card")
    return {"ok": True, "changed": message_todos.better_line(conn, mid, n, args.line), "line": args.line, "room": chat}


def operation(args, invocation) -> dict:
    """``vibe send --done`` and ``vibe send --edit … --todo``: a to-do the partner names, its own or the user's."""
    from core.caller_context import caller_context_from_env
    from storage.agent_session_rows import reserve_write_lock
    from storage.background_turn_runs import run_update_event_transaction

    if args.room_command == "strike":
        if not re.search(r"\w", args.text):
            return _refused("no_reason")
    else:
        args.line = one_line(args.line)
        if not args.line or len(args.line) > LINE_LIMIT:
            return _refused("line_too_long" if args.line else "no_line", count=len(args.line), limit=LINE_LIMIT)
    caller = caller_context_from_env(invocation.caller_env)
    if caller is None:
        return _refused("no_todo")
    engine, committing = invocation.stores.session_engine, False
    try:
        with run_update_event_transaction(engine) as conn:
            reserve_write_lock(conn)
            result = _locked(conn, caller.session_id, args)
            committing = True
    except Exception as exc:
        logging.getLogger(__name__).warning("To-do failed: %s", type(exc).__name__)
        return _refused("execution_unknown" if committing else "service_unavailable")
    if (room := result.pop("room", None)) and result["changed"]:
        try:
            message_todos.publish(engine, room)
        except Exception:
            logging.getLogger(__name__).warning("Could not show a changed to-do yet", exc_info=True)
    return result
