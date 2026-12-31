"""He asked in a topic, and the work on it failed. The reason and "try again" stand in the partner's main chat, once; in the topic
there was nothing at all, for ever (gate deputy and Product, 2026-12-31). So his last words there say that they got no answer, and
lead to that card.
"""
from __future__ import annotations

from collections.abc import Sequence
import json

from sqlalchemy import select, text as sql
from sqlalchemy.engine import Connection

from storage.models import MESSAGE_TURN_ID_SQL, message_deliveries
from storage.rooms import heard_id, person_of, shown_id
from storage.agent_session_rows import is_partner_topic


def attach(conn: Connection, rows: Sequence[dict], context=None) -> None:
    """``unanswered``: where the card stands that says why. For rows the reader may already see; the last one of each Turn alone.

    It goes by itself once the partner has said something there since, or is at it again."""
    his: dict[str, dict[str, dict]] = {}
    for row in rows:
        if (row.get("author"), row.get("type")) == ("user", "user") and not row.get("unsent") and is_partner_topic(row.get("session_id")):
            his.setdefault(row["session_id"], {})[heard_id(row["session_id"], row["id"])] = row
    for topic, asked in his.items():
        failed = conn.execute(sql(
            "SELECT d.message_id, t.id AS turn_id, t.session_id FROM json_each(:ids) j CROSS JOIN message_deliveries d ON d.message_id = j.value "
            "JOIN session_turns t ON t.id = d.turn_id WHERE +d.state = 'accepted' AND t.state = 'terminal' AND t.terminal_outcome <> 'completed'"),
            {"ids": json.dumps(list(asked))}).mappings().all()
        if not failed or (main := person_of(conn, topic)) is None or not _may_read(conn, context, main):
            continue
        for each in failed:
            row, turn_id = asked[each["message_id"]], each["turn_id"]
            if _last_of(conn, turn_id).get(topic) == row["id"] and (card := _card(conn, main, turn_id)) and not _told_since(conn, topic, row["created_at"]):
                row["unanswered"] = {"session_id": main, "message_id": card}


def _last_of(conn: Connection, turn_id: str) -> dict[str, str]:
    """The last message of his that this Turn took in, in each chat, whatever part of the chat is read."""
    from storage.seen_messages import said

    d = message_deliveries.c
    return said(conn, conn.scalars(select(d.message_id).where(d.turn_id == turn_id, d.state == "accepted", d.message_id.is_not(None))).all())


def about(conn: Connection, turn_id: str | None) -> list[str]:
    """His words in topics that this Turn decides about: its own, and those of the failure it tries again. A page that stands open
    is told of them anew."""
    from storage.message_deliveries import failure_retry_binding, get_delivery, get_turn

    found, seen = [], set()
    while turn_id and turn_id not in seen and (turn := get_turn(conn, turn_id)):
        seen.add(turn_id)
        found += [mid for topic, mid in _last_of(conn, turn_id).items() if is_partner_topic(topic)]
        first = get_delivery(conn, turn["initial_delivery_id"])
        turn_id = first and (failure_retry_binding(first) or {}).get("source_turn_id")
    return found


def _may_read(conn: Connection, context, main: str) -> bool:
    from storage.project_access_service import chat_visibility_role

    return context is None or chat_visibility_role(conn, context, main, bot_conversation=True) is not None


def _card(conn: Connection, main: str, turn_id: str) -> str | None:
    """The card about this Turn, or about the last try of its work. None while a try still waits or runs, and where none stands."""
    from storage.message_deliveries import get_delivery, get_turn

    found, seen = None, set()
    while turn_id not in seen:
        seen.add(turn_id)
        card = conn.execute(sql(
            f"SELECT id, json_extract(content_json, '$.failure_retry.delivery_id') AS again FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn "
            "AND +session_id = :main AND +type = 'notify' AND json_extract(metadata_json, '$.event') = 'backend_failure' ORDER BY created_at DESC LIMIT 1"),
            {"turn": turn_id, "main": main}).first()
        if card is None:
            return None  # Another end than a failure: his Stop, or a try that chose to say nothing.
        found = shown_id(card.id)
        if not (again := card.again and get_delivery(conn, card.again)):
            return found
        turn = again.get("turn_id") and get_turn(conn, again["turn_id"])
        if not turn or turn["state"] != "terminal":
            return None if again["state"] in ("queued", "reserved", "steering", "pending_steer", "accepted") else found
        turn_id = turn["id"]
    return found


def _told_since(conn: Connection, topic: str, at: str) -> bool:
    from storage.seen_messages import _answered

    return _answered(conn, topic, at)
