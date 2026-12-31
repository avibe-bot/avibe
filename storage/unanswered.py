"""He asked in a topic, and the work on it failed. The reason and "try again" stand in the partner's main chat, once; in the topic
there was nothing at all, for ever (gate deputy and Product, 2026-12-31). So his last words there say that they got no answer, and
lead to that card.
"""
from __future__ import annotations

from collections.abc import Sequence
import json

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection

from storage.models import MESSAGE_TURN_ID_SQL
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
        last: dict[str, dict] = {}
        for each in failed:
            row = asked[each["message_id"]]
            if (before := last.get(each["turn_id"])) is None or (before["created_at"], before["id"]) < (row["created_at"], row["id"]):
                last[each["turn_id"]] = row
        for turn_id, row in last.items():
            if (card := _card(conn, main, turn_id)) and not _told_since(conn, topic, row["created_at"]):
                row["unanswered"] = {"session_id": main, "message_id": card}


def _may_read(conn: Connection, context, main: str) -> bool:
    from storage.project_access_service import chat_visibility_role

    return context is None or chat_visibility_role(conn, context, main) is not None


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
