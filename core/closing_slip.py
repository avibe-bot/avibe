"""The last text of a Turn is a slip for the system, and prose in it that nobody was told comes back once.

Owner, 2026-12-27: nobody reads the final message of a Session that speaks with ``vibe send``. It is one JSON object:
what the Session has in hand, what this Turn did, what it means to do next. A model that answers there all the same
is told so once, and only when its words reached nobody. A silent Turn is left alone.
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice
import json
import re
from typing import Any, Iterable, Mapping

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection

from storage.models import MESSAGE_TURN_ID_SQL

KEYS = ("doing", "did", "next")
DID_LIMIT = 2000
#: ``author_name`` of the line that comes back. Its row stands in the memory of the Session, not in a chat.
NET = "closing_net"
#: Where a slip begins: a line of its own, perhaps behind a fence, that opens with one of its keys or with nothing.
_OPENS = re.compile(r'^[ \t]*(?:```[A-Za-z]*[ \t]*\n[ \t]*)?(?=\{\s*(?:"(?:doing|did|next)"|\}))', re.MULTILINE)
_FENCED_END = re.compile(r"\s*```[ \t]*(?=\n|\Z)")
_FENCE = re.compile(r"\A```[A-Za-z]*\s*\n(.*?)\n?\s*```\Z", re.DOTALL)


@dataclass(frozen=True)
class Slip:
    """``prose``: what is left of a text without its slips. Where it is the last one, words meant for somebody."""

    facts: Mapping[str, Any] = field(default_factory=dict)
    prose: str = ""


def _object(raw: str) -> dict | None:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def read(said: str) -> Slip:
    """Part a text into its slip and its words, with good will: a fence is allowed, words before or behind it too.

    A slip that was cut off is neither: nobody is shown a half, and none is taken.
    """
    body = said.strip()
    if not body:
        return Slip()
    fenced = _FENCE.match(body)
    whole = _object(fenced.group(1) if fenced else body)
    if whole is not None:
        return Slip(_known(whole))
    decoder, facts, words, at = json.JSONDecoder(), {}, [], 0
    for opening in islice(_OPENS.finditer(body), 8):  # A few tries, whatever the text is.
        if opening.start() < at:
            continue
        try:
            value, end = decoder.raw_decode(body, opening.end())
        except (ValueError, RecursionError):
            words.append(body[at:opening.start()])
            at = len(body)
            break
        words.append(body[at:opening.start()])
        facts = joined([facts, _known(value)])
        at = closing.end() if (closing := _FENCED_END.match(body, end)) and "`" in opening.group() else end
    words.append(body[at:])
    return Slip(facts, "\n".join(part for word in words if (part := word.strip())))


def _known(value: dict) -> dict:
    """What can be used of it. A broken key takes nothing else with it."""
    facts: dict[str, Any] = {key: " ".join(value[key].split()) for key in ("doing", "did") if isinstance(value.get(key), str)}
    plans = value.get("next")
    if isinstance(plans, dict):
        facts["next"] = {name.strip(): plan for name, plan in plans.items() if name.strip() and (plan is None or isinstance(plan, dict))}
    return facts


def joined(slips: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The slips of one Turn in their order: a later key counts over an earlier one, of ``next`` each plan for itself."""
    facts: dict[str, Any] = {}
    for slip in slips:
        plans = {**facts.get("next", {}), **slip.get("next", {})}
        facts.update(slip)
        if plans:
            facts["next"] = plans
    return facts


def of_turn(conn: Connection, session_id: str, turn_id: str) -> dict[str, Any]:
    """Everything the slips of this Turn said, also beside a command and also from before a restart."""
    raw = conn.execute(sql(
        f"SELECT content_json FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND session_id = :sid AND author = 'agent' "
        "AND context_seq IS NOT NULL AND (instr(content_json, 'doing') OR instr(content_json, 'did') OR instr(content_json, 'next')) "
        "ORDER BY context_seq"), {"turn": turn_id, "sid": session_id}).scalars()
    return joined(read(text_of(json.loads(row))).facts for row in raw)


def text_of(content: Mapping[str, Any]) -> str:
    blocks = ((content.get("model") or {}).get("message") or {}).get("content") or ()
    return "\n".join(block["text"] for block in blocks if isinstance(block, dict) and block.get("type") == "text" and block.get("text"))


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


#: What a slip said, in the metadata of the answer it stood in: ``did``, and that the slip was taken.
TAKEN = "closing"


def take(conn: Connection, session_id: str, row_id: str, facts: Mapping[str, Any], now: datetime) -> bool:
    """What the Session has in hand goes where ``vibe who`` reads it, what the Turn did stays with its answer.

    Once: the mark is written with them, so a Turn that ends again after a restart finds it. False then.
    """
    from core.services import who

    kept = {"did": facts["did"][:DID_LIMIT]} if facts.get("did") else {}
    taken = conn.execute(sql(
        f"UPDATE messages SET metadata_json = json_set(coalesce(metadata_json, '{{}}'), '$.{TAKEN}', json(:kept)) "
        f"WHERE id = :row AND session_id = :sid AND json_extract(metadata_json, '$.{TAKEN}') IS NULL"
    ), {"kept": json.dumps(kept), "row": row_id, "sid": session_id})
    if not taken.rowcount:
        return False
    if doing := "".join(c for c in facts.get("doing", "") if c.isprintable()).strip():
        with suppress(ValueError), conn.begin_nested():  # A line nobody may see takes nothing else with it.
            who.set_line(conn, session_id, doing if len(doing) <= who.LINE_LIMIT else doing[:who.LINE_LIMIT - 1] + "…", now)
    return True


def tell(conn: Connection, row_id: str, lines: list[str]) -> None:
    """What of the slip was not kept, for the next input of this Session and for no other."""
    conn.execute(sql(f"UPDATE messages SET metadata_json = json_set(metadata_json, '$.{TAKEN}.told', json(:lines)) WHERE id = :row"),
                 {"lines": json.dumps(lines, ensure_ascii=False), "row": row_id})


def untold(conn: Connection, session_id: str, turn_id: str) -> list[str]:
    """Those lines, while the answer they stand at is the last the Session gave: its next answer ends them."""
    raw = conn.execute(sql(
        f"SELECT json_extract(metadata_json, '$.{TAKEN}.told'), json_extract(metadata_json, '$.turn_id') FROM messages "
        "WHERE session_id = :sid AND author = 'agent' AND context_seq IS NOT NULL ORDER BY context_seq DESC LIMIT 1"), {"sid": session_id}).first()
    return json.loads(raw[0]) if raw and raw[0] and raw[1] != turn_id else []
