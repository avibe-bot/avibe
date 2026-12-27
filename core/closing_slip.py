"""The last text of a Turn is a slip for the system, and prose in it that nobody was told comes back once.

Owner, 2026-12-27: nobody reads the final message of a Session that speaks with ``vibe send``. It is one JSON object:
what the Session has in hand, what this Turn did, what it means to do next. A model that answers there all the same
is told so once, and only when its words reached nobody. A silent Turn is left alone.
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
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
#: Where a slip begins: an object that opens with one of its keys, or a line that is the empty one. An object that opens
#: with another key is words: ``{"answer": 42}`` is an answer.
_OPENS = re.compile(r'\{\s*"(?:doing|did|next)"\s*:|^\{\s*\}(?=[ \t]*$)', re.MULTILINE)
_FENCED_END = re.compile(r"\s*```[ \t]*(?=\n|\Z)")
#: Never fails on what it starts, so that a text without an end is walked once: an open string ends with the text.
_BRACES = re.compile(r'"(?:[^"\\]+|\\.?)*(?:"|\Z)|[{}]', re.DOTALL)


@dataclass(frozen=True)
class Slip:
    """``prose``: what is left of a text without its slips. Where it is the last one, words meant for somebody.

    ``broken``: a slip stood there that nobody can read. One that was only cut off is not broken.
    """

    facts: Mapping[str, Any] = field(default_factory=dict)
    prose: str = ""
    broken: bool = False


def _behind(text: str, opening: int) -> int | None:
    """Where the object that opens there ends, valid or not. None when the text ends first."""
    depth = 0
    for token in _BRACES.finditer(text, opening):
        if token.group() == "{":
            depth += 1
        elif token.group() == "}":
            depth -= 1
            if not depth:
                return token.end()
    return None


def _unfenced(words: str) -> str:
    """Without the opening of a fence at its end."""
    kept, _, last = words.rstrip().rpartition("\n")
    return kept if re.fullmatch(r"[ \t]*```[A-Za-z]*", last) else words


def read(said: str) -> Slip:
    """Part a text into its slips and its words, with good will: a fence is allowed, words before or behind it too.

    A slip that was cut off is neither: nobody is shown a half, and none is taken. Every sign is looked at a fixed number
    of times, whatever the text is.
    """
    slips, words, at, broken = [], [], 0, False
    while opening := _OPENS.search(said, at):
        start = opening.start()
        before, end = said[at:start], _behind(said, start)
        if end is None:
            words.append(_unfenced(before))
            at = len(said)
            break
        try:
            # Models write line breaks in a string, and halves of an emoji that nothing can store.
            whole = json.loads(said[start:end], strict=False)
            slips.append(_known(json.loads(json.dumps(whole, ensure_ascii=False).encode("utf-8", "replace"))))
        except (ValueError, RecursionError):
            broken = True
        if (closing := _FENCED_END.match(said, end)) and (inside := _unfenced(before)) != before:
            before, end = inside, closing.end()
        words.append(before)
        at = end
    rest = said[at:]
    cut = rest.rfind("{")
    if cut >= 0 and len(rest) - cut < 40 and any(f'{{"{key}":'.startswith("".join(rest[cut:].split())) for key in KEYS):
        rest = _unfenced(rest[:cut])  # Cut inside its first key.
    words.append(rest)
    return Slip(joined(slips), "\n".join(part for word in words if (part := word.strip())), broken)


def _known(value: dict) -> dict:
    """What can be used of it. A broken key takes nothing else with it."""
    facts: dict[str, Any] = {key: " ".join(value[key].split()) for key in ("doing", "did") if isinstance(value.get(key), str)}
    plans = value.get("next")
    if isinstance(plans, dict):
        facts["next"] = {" ".join(name.split()): plan for name, plan in plans.items() if name.strip() and (plan is None or isinstance(plan, dict))}
    return facts


def joined(slips: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The slips of one Turn in their order: a later key counts over an earlier one, of ``next`` each plan for itself."""
    facts: dict[str, Any] = {}
    plans: dict[str, Any] = {}
    for slip in slips:
        facts.update(slip)
        plans.update(slip.get("next", {}))
    if plans:
        facts["next"] = plans
    return facts


def of_turn(conn: Connection, session_id: str, turn_id: str) -> tuple[dict[str, Any], bool]:
    """Everything the slips of this Turn said, also beside a command and from before a restart, and whether one was broken."""
    from core.agent_core.messages import message_from_dict
    from storage.agent_transcript import render_text

    raw = conn.execute(sql(
        f"SELECT content_json FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND session_id = :sid AND author = 'agent' "
        "AND context_seq IS NOT NULL AND (instr(content_json, 'doing') OR instr(content_json, 'did') OR instr(content_json, 'next')) "
        "ORDER BY context_seq"), {"turn": turn_id, "sid": session_id}).scalars().all()
    slips = [read(render_text(message_from_dict(json.loads(row)["model"]["message"]))) for row in raw]
    return joined(slip.facts for slip in slips), any(slip.broken for slip in slips)


def reached_nobody(conn: Connection, turn_id: str, *, person: bool) -> bool:
    """Whether the words of this Turn are lost: a person asked and no person was told, or nothing went out at all."""
    from core.speech import spoken

    if any(word.kind == "room" or not person for word in spoken(conn, turn_id)):
        return False
    # ``reply`` keeps its receipt on the response that made the call. A chat app's room is people.
    for metadata in conn.execute(sql(
        f"SELECT metadata_json FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND instr(metadata_json, '\"im_send_') > 0"
    ), {"turn": turn_id}).scalars().all():
        for key, value in json.loads(metadata).items():
            if key.startswith("im_send_") and isinstance(value, str):
                with suppress(ValueError, AttributeError):
                    if json.loads(value).get("ok") is True:
                        return False
    return True


def came_back(conn: Connection, session_id: str, turn_id: str) -> int | None:
    """The place of the line in the memory of the Session, while it is the last thing that came in during this Turn.

    The work of the Turn was done by then, and its final is the answer before that place, also across a restart.
    Whatever comes in later is new work.
    """
    from storage.agent_transcript import INPUT_TYPES

    types = ", ".join(f"'{kind}'" for kind in INPUT_TYPES)
    last = conn.execute(sql(
        f"SELECT context_seq, author_name, {MESSAGE_TURN_ID_SQL} FROM messages WHERE session_id = :sid AND context_seq IS NOT NULL "
        f"AND type IN ({types}) AND id NOT LIKE 'stop:%' ORDER BY context_seq DESC LIMIT 1"), {"sid": session_id}).first()
    return last[0] if last and last[1] == NET and last[2] == turn_id else None


def asked_at(conn: Connection, session_id: str, turn_id: str) -> str:
    """Where the person of this Turn spoke last, as ``vibe send`` takes it; else the Session's own main chat."""
    from core.agent_input import resolve_room_input
    from storage import rooms

    heard = conn.execute(sql(
        "SELECT d.* FROM message_deliveries d JOIN messages m ON m.id = d.message_id WHERE d.turn_id = :turn AND d.state = 'accepted' "
        "AND m.author = 'user' ORDER BY m.context_seq IS NULL DESC, m.context_seq DESC LIMIT 1"), {"turn": turn_id}).mappings().first()
    room = resolve_room_input(conn, session_id, dict(heard), {"platform": "avibe", "source": "user"}) if heard else None
    return f"{room.address}/{room.number}" if room and room.number else room.address if room else rooms.address_of(session_id)


def bring_back(conn: Connection, session_id: str, turn_id: str, *, person: bool) -> tuple[str, str] | None:
    """The line for words that are lost, kept as an input of this very Turn: its row and its text. None when they are not.

    It stands in the memory of the Session alone: the mark of its id keeps it out of every chat.
    """
    from core.speaking_texts import unheard_line
    from storage import messages_service

    if not reached_nobody(conn, turn_id, person=person):
        return None
    # A process that died before the answer to it was written left one behind.
    left = conn.execute(sql(
        f"SELECT id, content_text FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND author_name = :net AND context_seq IS NULL LIMIT 1"),
        {"turn": turn_id, "net": NET}).first()
    if left:
        return left[0], left[1]
    line = unheard_line(asked_at(conn, session_id, turn_id))
    row = messages_service.append(
        conn, scope_id=None, session_id=session_id, platform="avibe", author="harness", author_name=NET, source="harness",
        message_type="harness", text=line, metadata={"turn_id": turn_id}, private_topic=True, read_on_insert=True)
    return row["id"], line


#: What a slip said, in the metadata of the answer it stood in: ``did``, and that the slip was taken.
TAKEN = "closing"


def taken(conn: Connection, row_id: str) -> bool:
    return conn.execute(sql(f"SELECT 1 FROM messages WHERE id = :row AND json_extract(metadata_json, '$.{TAKEN}') IS NOT NULL"),
                        {"row": row_id}).first() is not None


def take(conn: Connection, session_id: str, row_id: str, facts: Mapping[str, Any], told: list[str], now: datetime) -> None:
    """What the Session has in hand goes where ``vibe who`` reads it, what the Turn did stays with its answer.

    ``told``: what of the slip was not kept, for the next input of this Session and for no other. The mark is written with
    them, so a Turn that ends again after a restart finds it. The plans were set before: by name they are the same ones
    the second time.
    """
    from core.services import who

    kept = {"did": facts["did"][:DID_LIMIT]} if facts.get("did") else {}
    conn.execute(sql(
        f"UPDATE messages SET metadata_json = json_set(coalesce(metadata_json, '{{}}'), '$.{TAKEN}', json(:kept)) WHERE id = :row AND session_id = :sid"
    ), {"kept": json.dumps({**kept, **({"told": told} if told else {})}), "row": row_id, "sid": session_id})
    if doing := "".join(c for c in facts.get("doing", "") if c.isprintable()).strip():
        with suppress(ValueError), conn.begin_nested():  # A line nobody may see takes nothing else with it.
            who.set_line(conn, session_id, doing if len(doing) <= who.LINE_LIMIT else doing[:who.LINE_LIMIT - 1] + "…", now)


def untold(engine: Any, session_id: str, delivery_id: str) -> list[str]:
    """Those lines, for the first input that asks: from then on they are its own, also when it is read again."""
    with engine.connect() as conn:
        row = conn.execute(sql(
            f"SELECT id, json_extract(metadata_json, '$.{TAKEN}.told'), json_extract(metadata_json, '$.{TAKEN}.told_with') FROM messages "
            "WHERE session_id = :sid AND author = 'agent' AND context_seq IS NOT NULL ORDER BY context_seq DESC LIMIT 1"), {"sid": session_id}).first()
    if not row or not row[1] or row[2] not in (None, delivery_id):
        return []
    if row[2] is None:
        with engine.begin() as conn:
            if not conn.execute(sql(
                f"UPDATE messages SET metadata_json = json_set(metadata_json, '$.{TAKEN}.told_with', :input) "
                f"WHERE id = :row AND json_extract(metadata_json, '$.{TAKEN}.told_with') IS NULL"), {"input": delivery_id, "row": row[0]}).rowcount:
                return []
    return json.loads(row[1])
