"""The last text of a Turn is a slip for the system, and prose in it that nobody was told comes back once.

Owner, 2026-12-27: nobody reads the final message of a Session that speaks with ``vibe send``. It is one JSON object:
what the Session has in hand, what this Turn did, what it means to do next. A model that answers there all the same
is told so once, and only when its words reached nobody. A silent Turn is left alone.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import islice
import json
import re
from typing import Any, Mapping

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection

from storage.models import MESSAGE_TURN_ID_SQL

KEYS = ("doing", "did", "next")
#: ``author_name`` of the line that comes back. Its row stands in the memory of the Session, not in a chat.
NET = "closing_net"
_OPENS = re.compile(r"^[ \t]*\{", re.MULTILINE)
_FENCE = re.compile(r"\A```[A-Za-z]*\s*\n(.*?)\n?\s*```\Z", re.DOTALL)


@dataclass(frozen=True)
class Slip:
    """``prose``: words meant for somebody, beside a slip or without one."""

    facts: Mapping[str, Any] = field(default_factory=dict)
    prose: bool = False


def _object(raw: str) -> dict | None:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def read(final: str) -> Slip:
    """With good will: a fence is allowed, and a slip behind or before prose still counts, as does the prose."""
    body = final.strip()
    if not body:
        return Slip()
    fenced = _FENCE.match(body)
    whole = _object(fenced.group(1) if fenced else body)
    if whole is not None:
        return Slip(_known(whole))
    decoder = json.JSONDecoder()
    for start in islice(_OPENS.finditer(body), 8):  # A slip begins a line. A few tries, whatever the text is.
        try:
            value, _ = decoder.raw_decode(body, start.end() - 1)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict) and set(value) & set(KEYS):
            return Slip(_known(value), prose=True)
    return Slip(prose=True)


def _known(value: dict) -> dict:
    """What can be used of it. A broken key takes nothing else with it."""
    facts: dict[str, Any] = {key: " ".join(value[key].split()) for key in ("doing", "did") if isinstance(value.get(key), str)}
    plans = value.get("next")
    if isinstance(plans, dict):
        facts["next"] = {name.strip(): plan for name, plan in plans.items() if name.strip() and (plan is None or isinstance(plan, dict))}
    return facts


def reached_nobody(conn: Connection, turn_id: str, *, person: bool) -> bool:
    """Whether the words of this Turn are lost: a person asked and no person was told, or nothing went out at all."""
    from core.speech import spoken

    if any(word.kind == "room" or not person for word in spoken(conn, turn_id)):
        return False
    # ``reply`` keeps its receipt on the response that made the call. A chat app's room is people.
    for metadata in conn.execute(sql(
        f"SELECT metadata_json FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND instr(metadata_json, '\"im_send_') > 0"
    ), {"turn": turn_id}).scalars():
        receipts = [_object(value) for key, value in json.loads(metadata).items() if key.startswith("im_send_") and isinstance(value, str)]
        if any(receipt and receipt.get("ok") is True for receipt in receipts):
            return False
    return True


def came_back(conn: Connection, turn_id: str) -> bool:
    """Once per Turn, also across a restart."""
    return conn.execute(sql(
        f"SELECT 1 FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND author = 'harness' AND author_name = :net LIMIT 1"
    ), {"turn": turn_id, "net": NET}).first() is not None


def bring_back(conn: Connection, session_id: str, turn_id: str, final: str, *, address: str | None, person: bool) -> tuple[str, str] | None:
    """The line for words that are lost, kept as an input of this very Turn: its row and its text. None when they are not.

    It stands in the memory of the Session alone: the mark of its id keeps it out of every chat.
    """
    from core.speaking_texts import unheard_line
    from storage import messages_service, rooms

    if not read(final).prose or not reached_nobody(conn, turn_id, person=person) or came_back(conn, turn_id):
        return None
    line = unheard_line(address or rooms.address_of(session_id))
    row = messages_service.append(
        conn, scope_id=None, session_id=session_id, platform="avibe", author="harness", author_name=NET, source="harness",
        message_type="harness", text=line, metadata={"turn_id": turn_id}, private_topic=True, read_on_insert=True)
    return row["id"], line
