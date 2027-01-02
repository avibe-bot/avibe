"""What a Session has in hand, by name, and who waits for which of it.

The Sessions write it themselves in their closing slip (``core.closing_slip``): ``doing`` and ``next``. Only what is written
there counts. Nothing is ever guessed from words, and there is no clock in it (owner's yes, 2026-12-29).

What has to be told goes into ``matter_news`` in the very transaction that finds it. ``core.handlers.matter_news`` makes an
input of each, so that neither a restart nor a Session that cannot be reached right now loses one.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import islice
import json
import logging
import re
from typing import Any, Iterable, Iterator, Mapping
import unicodedata

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection

from storage.agent_mailbox import HAS_COME
from storage.rooms import TOPIC_INPUT

logger = logging.getLogger(__name__)

#: Characters of a name, of a line, and of what a Session tells itself; and so many of each at once.
LONGEST_NAME, LONGEST_LINE, LONGEST_MESSAGE, MOST = 80, 280, 4000, 20
#: Whoever is waited for most is never idle: a Watch of his always stands (counted, 2026-12-29). So he is asked after so many
#: of his own Turns too, in which the words about the matter stayed the same.
SAME_WORDS = 10
#: So long a maker who does nothing is left alone. He is asked once, and what he wrote a moment ago is no news to anybody.
REST = timedelta(minutes=30)
#: So long after the user has written there a wait for his answer may stand before its Session is asked once whether it has come.
HIS_REST = timedelta(hours=1)
HOWS = ("done", "dropped")
#: ``heard`` of a wait that led back to itself. For an end it is the time of that end.
CIRCLE = "circle"
#: A wait that still stands: neither its answer nor the end of its matter has come.
STANDS = "came_with IS NULL AND heard IS NULL"
#: The Turn of a Session that runs now, by the index of the live one: by the state alone SQLite reads every Turn the chat
#: ever had, 1.5 s for one partner (owner's data, 2027-01-02).
_RUNS = "session_id = :sid AND state IN ('starting', 'active') AND state = 'active'"


@contextmanager
def aside(conn: Connection, session_id: str) -> Iterator[None]:
    """For what goes along in somebody else's transaction: a fault in here is undone and logged, and that one goes on."""
    try:
        with conn.begin_nested():
            yield
    except Exception:
        if not conn.connection.driver_connection.in_transaction:
            raise  # SQLite has rolled back everything, the other's part too.
        logger.warning("What Session=%s has in hand and waits for was left as it stands", session_id, exc_info=True)


class NotKept(ValueError):
    """Why a matter or a wait was not kept, in words for the Session that wrote it."""


class Heard(NotKept):
    """It waits for what this Session has been told of, mostly by habit, or for what wakes it anyhow. No loss: worth no step of its own."""


@dataclass(frozen=True)
class End:
    key: str
    name: str
    how: str
    words: str


#: What our own lines are built with. A name and a line stand in them, and close or open none.
_OURS = str.maketrans({"[": "(", "]": ")", "<": "(", ">": ")", '"': "'"})


def plain(words: Any) -> str:
    return "".join(c for c in " ".join(str(words).translate(_OURS).split()) if c.isprintable())


def named(name: Any) -> tuple[str, str]:
    """The key a name is found by, and the name as it is shown. Spaces and capitals do not matter."""
    shown = " ".join(unicodedata.normalize("NFC", str(name)).translate(_OURS).split())
    if not shown or not shown.isprintable():
        raise NotKept("it has no name")
    if len(shown) > LONGEST_NAME:
        raise NotKept(f"its name is longer than {LONGEST_NAME} characters")
    return shown.casefold(), shown


def by_name(entries: Mapping[str, Any]) -> dict[str, tuple[str, Any]]:
    """A later spelling counts over an earlier one before ends are applied first."""
    latest = {}
    for name, value in entries.items():
        try:
            key = named(name)[0]
        except NotKept:
            key = name  # Keep it for the refusal.
        latest[key] = (name, value)
    return latest


_ANGLES = str.maketrans({"<": "‹", ">": "›"})


def _line(words: Any) -> str:
    # Only free text: names keep their original spelling and lookup key.
    line = plain(str(words).translate(_ANGLES))
    return line if len(line) <= LONGEST_LINE else line[:LONGEST_LINE - 1] + "…"


def _json(authority: Mapping[str, Any] | None) -> str | None:
    """None is the owner at this machine. An empty snapshot is not: it is somebody whose rights could not be read."""
    return None if authority is None else json.dumps(authority)


def _same_person(one: str | None, other: str | None) -> bool:
    from storage.message_deliveries import person_of
    from vibe.authorization import same_person

    return one == other or same_person(*(person_of(None if each is None else _object(each)) for each in (one, other)))


def in_hand(conn: Connection, session_id: str) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql(
        "SELECT * FROM session_matters WHERE session_id = :sid AND ended IS NULL ORDER BY begun_at, key"), {"sid": session_id}).mappings()]


#: What an Agent writes for its kind: addresses of Sessions, topics and letters, ids of Watches and Runs, commits; and the small
#: word before one, which would hang in the air. It goes by their looks, so it finds most of them and never all.
_FOR_AGENTS = re.compile(
    r"(?:\b(?:at|on|to|by|from|with|in|as|of)\s+|@\s*)?(?:#[<‹][^<>‹›\s]+[>›]|\b(?:ses|top)(?=[0-9a-z]*\d)[0-9a-z]{10}\b(?:/[\w#.-]+)?|\b(?:msg|trn|run|turn|task|dpl|src|job)_(?=\w*\d)[0-9A-Za-z]{6,}\b"
    r"|\b[a-z][\w-]*/\d{3,}\b|(?<![\w/])/\d{4,}\b|[(（]\d{5}[)）]|(?<=\brun )\d{11}\b|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b)")
_TIDY = ((re.compile(r"[(（]\s*[,;，；、]?\s*[)）]"), ""), (re.compile(r"\s+(?=[,.;:)，。；：、）])"), ""), (re.compile(r"(?<=[(（])[\s,;，；、]+"), ""),
         (re.compile(r"\s{2,}"), " "), (re.compile(r"^[\s,.;:，。；：、]+|[\s,;:，；：、]+$"), ""))


def for_a_person(words: str) -> str:
    """The same words on a page of the user, who cannot do anything with an id."""
    words = _FOR_AGENTS.sub("", re.sub(r"@[<‹](?:\w+:)?([^<>‹›\s]+)[>›]", r"\1", words))
    for found, instead in _TIDY:
        words = found.sub(instead, words)
    return words


def on_the_page(conn: Connection, session_ids: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    """What each of these Sessions has in hand, the one with the newest words first. ``set_at``: since when they stand."""
    found: dict[str, list[dict[str, Any]]] = {}
    for row in conn.execute(sql("SELECT session_id, name, line, set_at FROM json_each(:ids) j CROSS JOIN session_matters m ON m.session_id = j.value "
                                "WHERE m.ended IS NULL ORDER BY m.set_at DESC, m.begun_at DESC, m.key"), {"ids": json.dumps(list(session_ids))}).mappings():
        found.setdefault(row["session_id"], []).append(
            {"name": for_a_person(row["name"]) or row["name"], "line": for_a_person(row["line"] or ""), "set_at": row["set_at"]})
    return found


def hold(conn: Connection, session_id: str, turn_id: str, doing: Mapping[str, Any], now: datetime, *,
         authority: Mapping[str, Any] | None = None) -> list[str]:
    """Take what the slip says is in hand; returns what was not kept, as lines. What is not named stands as it did.

    What has ended goes to everybody who waits for it. If nobody does, whoever had asked for that work hears of it once,
    unless he has had a word since.
    """
    told, stamp, whose_words = {}, now.isoformat(timespec="milliseconds"), _json(authority)
    held = {row["key"]: row for row in in_hand(conn, session_id)}
    # Free places before admitting new names, but keep both admissions and refusals in slip order.
    for name, value in sorted(by_name(doing).values(), key=lambda item: isinstance(item[1], str)):
        try:
            key, shown = named(name)
            old = held.get(key)
            if (end := _end(key, old["name"] if old else shown, value)) and old is None and _is_over(conn, session_id, key):
                continue  # Said again by habit: everybody has heard it.
            if end:
                _finish(conn, session_id, end, old, old or _asked_by(conn, turn_id), stamp, whose_words)
                held.pop(key, None)
            elif not isinstance(value, str):
                raise NotKept('write one line, or {"done": "…"} or {"dropped": "…"}')
            elif old is not None:
                if (line := _line(value)) != old["line"]:
                    conn.execute(sql("UPDATE session_matters SET line = :line, set_at = :at, set_turn = :turn, authority_json = :whose WHERE session_id = :sid AND key = :key"),
                                 {"line": line, "at": stamp, "turn": turn_id, "whose": whose_words, "sid": session_id, "key": key})
            elif len(held) >= MOST:
                raise NotKept(f"you have {MOST} matters in hand already; end one with done or dropped")
            else:
                held[key] = {"key": key, "name": shown, "line": _line(value), "begun_at": stamp, **_asked_by(conn, turn_id)}
                conn.execute(sql(  # One that ended under this name before gives way.
                    "INSERT OR REPLACE INTO session_matters(session_id, key, name, line, set_at, set_turn, begun_at, begun_by, letter, authority_json) "
                    "VALUES (:sid, :key, :name, :line, :begun_at, :turn, :begun_at, :begun_by, :letter, :whose)"),
                    {**held[key], "sid": session_id, "turn": turn_id, "whose": whose_words})
        except NotKept as why:
            told[name] = f'"{plain(name)[:LONGEST_NAME]}" in doing was not kept: {why}.'
    return [told[name] for name in doing if name in told]


def _end(key: str, shown: str, value: Any) -> End | None:
    if value is None:
        return End(key, shown, "dropped", "")
    if isinstance(value, Mapping) and len(value) == 1 and (how := next(iter(value))) in HOWS and isinstance(value[how], (str, type(None))):
        return End(key, shown, how, _line(value[how] or ""))
    return None


def _is_over(conn: Connection, session_id: str, key: str) -> bool:
    return conn.execute(sql("SELECT 1 FROM session_matters WHERE session_id = :sid AND key = :key AND ended IS NOT NULL"),
                        {"sid": session_id, "key": key}).first() is not None


def _asked_by(conn: Connection, turn_id: str) -> dict[str, str | None]:
    """The Session whose letter began this Turn, and the Run of that letter. A person hears of his work from the Session itself,
    with ``vibe send``."""
    row = conn.execute(sql(
        "SELECT r.source_actor, r.id FROM session_turns t JOIN agent_runs r ON r.delivery_id = t.initial_delivery_id "
        "JOIN agent_sessions s ON s.id = r.source_actor WHERE t.id = :turn AND r.source_kind = 'agent' AND r.source_actor <> t.session_id"),
        {"turn": turn_id}).first()
    return dict(zip(("begun_by", "letter"), row or (None, None)))


def _asked_for_work(conn: Connection, letter: str | None) -> bool:
    """Whether the maker read ``write back when done`` above it. A matter can be named first in a Turn that began with mere news:
    whoever wrote that never asked for it."""
    return conn.execute(sql("SELECT 1 FROM agent_runs WHERE id = :letter AND coalesce(json_extract(metadata_json, '$.no_reply'), 0) = 0"),
                        {"letter": letter}).first() is not None


def _finish(conn: Connection, session_id: str, end: End, old: Mapping[str, Any] | None, began: Mapping[str, Any], stamp: str, whose_words: str | None) -> None:
    asked_by = began["begun_by"] if _asked_for_work(conn, began["letter"]) else None
    # It stays to be found: somebody may be writing just now that he waits for it.
    conn.execute(sql("INSERT OR REPLACE INTO session_matters(session_id, key, name, line, set_at, begun_at, ended, authority_json) VALUES (:sid, :key, :name, :line, :at, :begun, :how, :whose)"),
                 {"sid": session_id, "whose": whose_words, "key": end.key, "name": end.name, "line": end.words, "at": stamp, "begun": old["begun_at"] if old else stamp, "how": end.how})
    conn.execute(sql("DELETE FROM session_matters WHERE session_id = :sid AND ended IS NOT NULL AND key NOT IN ("
                     " SELECT key FROM session_matters WHERE session_id = :sid AND ended IS NOT NULL ORDER BY set_at DESC, key LIMIT :most)"),
                 {"sid": session_id, "most": MOST})
    waiting = conn.execute(sql(f"SELECT * FROM session_waits WHERE on_session = :sid AND on_key = :key AND {STANDS}"),
                           {"sid": session_id, "key": end.key}).mappings().all()
    over = {"name": end.name, "line": end.words, "ended": end.how, "set_at": stamp, "authority_json": whose_words}
    for wait in waiting:
        _it_ended(conn, wait, over, stamp, letter=began["letter"] if wait["session_id"] == asked_by else None)
    # For whoever waits for the answer to the letter it began with, this is that answer: no other one need come.
    by_letter = _waits_on(conn, began, session_id)
    for wait in by_letter:
        _it_ended(conn, wait, over, stamp, letter=began["letter"])
    if not waiting and not by_letter and end.how == "done" and asked_by and not _has_heard(conn, session_id, asked_by, old["begun_at"] if old else None, stamp):
        _tell(conn, asked_by, {"kind": "nobody_waits", "of": session_id, "matter": end.name, "words": end.words, "authority_json": whose_words, "letter": began["letter"]}, stamp)


#: Letters of a Session that whoever they are for has not read: those of the Turn it is in, and those in the inbox. ``+``: by what lies
#: unread there, or SQLite reads every letter the two ever exchanged. One older than the letter ``:n`` is no answer to it.
ON_ITS_WAY = (
    "SELECT m.number, m.answers FROM agent_messages m LEFT JOIN agent_runs r ON r.id = m.run_id LEFT JOIN message_deliveries d ON d.id = r.delivery_id "
    "WHERE m.sender_session_id = :sid AND m.receiver_session_id = :to AND m.held_state IS NULL AND r.status IN ('pending', 'queued', 'running', 'processing') "
    f"AND coalesce(d.state, '') <> 'accepted' AND m.created_at >= (SELECT substr(started_at, 1, 19) FROM session_turns WHERE {_RUNS}) "
    "UNION ALL SELECT number, answers FROM agent_messages WHERE receiver_session_id = :to AND held_state = 'waiting' AND +sender_session_id = :sid AND number > :n")


def _waits_on(conn: Connection, began: Mapping[str, Any], session_id: str) -> list[dict[str, Any]]:
    """The waits that the answer to the letter with which a matter of this Session began would bring back. Not those for which a letter
    of it is on its way or lies in the inbox: the note stands above that one, and nobody is woken for what was to wake nobody."""
    number = conn.execute(sql("SELECT number FROM agent_messages WHERE run_id = :letter"), {"letter": began["letter"]}).scalar() if began["letter"] else None
    if not number:
        return []
    found = _written_for(conn, waits(conn, began["begun_by"]), [(session_id, number, number)])
    coming = [(session_id, *letter) for letter in conn.execute(sql(ON_ITS_WAY), {"sid": session_id, "to": began["begun_by"], "n": number})] if found else []
    brought = {row["key"] for row in _written_for(conn, found, coming)}
    return [row for row in found if row["key"] not in brought]


def _it_ended(conn: Connection, wait: Mapping[str, Any], over: Mapping[str, Any], stamp: str, *, letter: str | None = None) -> None:
    """Told with both facts, and with the rights the wait was written with. So the maker's words come along only where they were
    written for the same person: his ``done`` is no way to more rights. ``letter``: the one of this Session that it answers."""
    words = over["line"] if _same_person(over["authority_json"], wait["authority_json"]) else ""
    _tell(conn, wait["session_id"], {"kind": over["ended"], "of": wait["on_session"], "matter": over["name"], "words": words, "next": _own(wait), "letter": letter}, stamp)
    _has_come(conn, wait, over["set_at"])


def _has_come(conn: Connection, wait: Mapping[str, Any], heard: str) -> None:
    """The wait stays to be known by what it was told of: written again by habit it would wake its own Session without end."""
    conn.execute(sql("UPDATE session_waits SET heard = :heard WHERE session_id = :sid AND key = :key"), {"heard": heard, "sid": wait["session_id"], "key": wait["key"]})
    conn.execute(sql("DELETE FROM session_waits WHERE session_id = :sid AND heard IS NOT NULL AND key NOT IN ("
                     " SELECT key FROM session_waits WHERE session_id = :sid AND heard IS NOT NULL ORDER BY heard DESC, key LIMIT :most)"),
                 {"sid": wait["session_id"], "most": MOST})


def _has_heard(conn: Connection, session_id: str, asked_by: str, since: str | None, stamp: str) -> bool:
    """Whether the maker has written to whoever asked since the matter began. One that began and ended in the same Turn: since that Turn began."""
    since = since or conn.execute(sql(f"SELECT started_at FROM session_turns WHERE {_RUNS}"), {"sid": session_id}).scalar() or stamp
    return conn.execute(sql(  # As text, so that the index of the pair bounds it: to the millisecond, or to the second where there is no more.
        "SELECT 1 FROM agent_messages WHERE sender_session_id = :sid AND receiver_session_id = :to AND created_at >= :since LIMIT 1"),
        {"sid": session_id, "to": asked_by, "since": since[:23].rstrip("Z")}).first() is not None


def _own(wait: Mapping[str, Any]) -> dict[str, Any]:
    return {key: wait[key] for key in ("name", "message", "written_at", "authority_json")}


def _tell(conn: Connection, session_id: str, facts: Mapping[str, Any], stamp: str) -> None:
    conn.execute(sql("INSERT INTO matter_news(session_id, facts_json, created_at) VALUES (:sid, :facts, :at)"),
                 {"sid": session_id, "facts": json.dumps(facts, ensure_ascii=False), "at": stamp})


def has_news(conn: Connection, session_id: str) -> bool:
    """Whether something waits to be told to this Session: it will move."""
    return conn.execute(sql("SELECT 1 FROM matter_news WHERE session_id = :sid LIMIT 1"), {"sid": session_id}).first() is not None


def waits(conn: Connection, session_id: str) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql(
        f"SELECT * FROM session_waits WHERE session_id = :sid AND {STANDS} ORDER BY written_at, key"), {"sid": session_id}).mappings()]


def wait(conn: Connection, session_id: str, name: Any, plan: Any, now: datetime, *, authority: Mapping[str, Any] | None = None,
         stranger: bool = False) -> None:
    """Set, change or drop one wait. Named again it keeps what is not said anew; null drops it.

    ``stranger``: somebody in a room of a chat app who is not the user spoke in this Turn (``by_a_stranger``)."""
    key, shown = named(name)
    old = next((row for row in waits(conn, session_id) if row["key"] == key), None)
    if plan is None:
        conn.execute(sql("DELETE FROM session_waits WHERE session_id = :sid AND key = :key AND heard IS NULL"), {"sid": session_id, "key": key})
        conn.execute(sql("DELETE FROM runtime_records WHERE id = :id"), {"id": f"{_ASKED}{session_id}:{key}"})
        return
    if not isinstance(plan, Mapping):
        raise NotKept("write what it waits for and your message")
    message = plan.get("message", old["message"] if old else None)
    if not isinstance(message, str) or not message.strip():
        raise NotKept("it has no message")
    if len(message) > LONGEST_MESSAGE:
        raise NotKept(f"its message is longer than {LONGEST_MESSAGE} characters")
    whose_words = _json(authority)
    written_at = waiting_since = now.isoformat(timespec="milliseconds")
    if old and "message" not in plan:  # The words stay whose they were, or they would come back with somebody else's rights.
        if not (_same_person(old["authority_json"], whose_words) and bool(old["stranger"]) == stranger):
            raise NotKept("somebody else spoke when you wrote its message; write the message again too")
        written_at = old["written_at"]
    if old is None and len(waits(conn, session_id)) >= MOST:
        raise NotKept(f"you wait for {MOST} things already; drop one with null")
    if "after" in plan or old is None:
        target = _target(conn, session_id, plan.get("after"))
    else:
        target = {column: old[column] for column in ("address", "on_session", "on_key", "on_number")}
    # New words have their own date, but are not a new arrival at the same matter.
    if old and target["on_key"] and target["on_session"] == old["on_session"] and target["on_key"] == old["on_key"]:
        waiting_since = old["waiting_since"] or old["written_at"]
    over = conn.execute(sql("SELECT * FROM session_matters WHERE session_id = :sid AND key = :key AND ended IS NOT NULL"),
                        {"sid": target["on_session"], "key": target["on_key"]}).mappings().first() if target["on_session"] else None
    struck = conn.execute(sql(  # Nothing more comes of it, and it would end every wait on it at once, again and again.
        f"SELECT t.struck_by FROM agent_messages a CROSS JOIN message_todos t WHERE a.number = :n AND {_STRUCK}"),
        {"n": target["on_number"]}).scalar() if target["on_number"] else None
    if struck:
        raise NotKept(f"{target['address']} " + ("gave way to a newer message of yours; wait for that one" if struck == "moved" else "is struck off the user's list already"))
    heard = conn.execute(sql(  # That very end, or the answer that has just come to this message.
        "SELECT key = :key AND message = :message FROM session_waits WHERE session_id = :sid AND ((on_session = :on_session AND on_key = :on_key AND heard = :over) "
        " OR (on_number = :on_number AND came_with IS NOT NULL))"),
        {"sid": session_id, "key": key, "message": message, **target, "over": over and over["set_at"]}).scalars().all()
    if any(heard):  # Word for word the same is a habit.
        raise Heard(f"you have been told of {target['address']}, and it wakes you no more")
    if heard and over:  # Anything else means a new one of that name, which is not there yet.
        raise NotKept(f"{target['address']} has ended, as you were told; wait for it once it is in hand again, or write to {target['address'].partition('/')[0]}")
    if conn.execute(sql("SELECT 1 FROM session_waits WHERE session_id = :sid AND on_session = :on_session AND on_key = :on_key AND heard = :circle LIMIT 1"),
                    {"sid": session_id, "circle": CIRCLE, **target}).first() and _ring(conn, {"session_id": session_id, "key": key, **target}):
        raise NotKept(f"{target['address']} waits for you, as you were told; go on yourself, or write to it")
    conn.execute(sql(
        "INSERT OR REPLACE INTO session_waits(session_id, key, name, message, address, on_session, on_key, on_number, written_at, waiting_since, authority_json, stranger) "
        "VALUES (:sid, :key, :name, :message, :address, :on_session, :on_key, :on_number, :at, :since, :authority, :stranger)"),
        {"sid": session_id, "key": key, "name": old["name"] if old else shown, "message": message, **target,
         "at": written_at, "since": waiting_since, "authority": whose_words, "stranger": int(stranger)})
    if over:  # It ended while this was being written: it comes back at once.
        mine = conn.execute(sql("SELECT * FROM session_waits WHERE session_id = :sid AND key = :key"), {"sid": session_id, "key": key}).mappings().one()
        _it_ended(conn, mine, over, now.isoformat(timespec="milliseconds"))


def by_a_stranger(conn: Connection, turn_id: str) -> bool:
    """Whether somebody who is not the user spoke in this Turn, in a room of a chat app, or in one whose work it carries on after
    a quota, a Retry or a failure. No snapshot of rights says so."""
    from storage.message_revisions import work_of

    return conn.execute(sql(
        "SELECT 1 FROM json_each(:turns) t CROSS JOIN message_deliveries d ON d.turn_id = t.value AND +d.state = 'accepted' JOIN messages m ON m.id = d.message_id "
        "JOIN json_each(json_insert(coalesce(json_extract(m.metadata_json, '$.merged_harness_sources'), '[]'), "
        " '$[#]', json_extract(m.metadata_json, '$.scheduled_provenance.platform_specific'))) said "
        "WHERE said.type = 'object' AND json_extract(said.value, '$.im_origin') IS NOT NULL "
        "AND coalesce(json_extract(said.value, '$.im_origin.role'), '') <> 'admin' LIMIT 1"),
        {"turns": json.dumps(list(work_of(conn, turn_id)))}).first() is not None


#: A letter of its own to another Session, and how far an answer to it has come.
_LETTER = (
    f"SELECT m.receiver_session_id AS receiver, (SELECT max(CASE WHEN {HAS_COME} THEN 'here' WHEN a.held_state = 'waiting' THEN 'unread' END) FROM agent_messages a "
    " LEFT JOIN agent_runs ar ON ar.id = a.run_id LEFT JOIN message_deliveries ad ON ad.id = ar.delivery_id "
    " WHERE a.answers = m.number AND a.sender_session_id <> :sid) AS answer "
    "FROM agent_messages m WHERE m.number = :n AND m.sender_session_id = :sid AND m.receiver_session_id <> :sid")


def _target(conn: Connection, session_id: str, after: Any) -> dict[str, Any]:
    """What ``after`` names: a matter another Session has in hand; a message of its own, to the user or to a Session; or else the
    Session itself, for its next letter: of 92 refused plans 74 named a letter or another Session, and a letter came every time.
    Only a name that is not among those it has in hand comes back with the list: of 16 such writers 9 then found the one they had
    meant, and few of these were alike ("reading aloud", 「念出来」; owner's data, 2027-01-02).

    A letter that is waited for wakes its receiver anyway. So ``on_key`` holds what stood behind the Session, the number of the own
    letter among it, and is empty where nothing did (``_brings``)."""
    if not isinstance(after, str) or not after.strip():
        raise NotKept("it does not say what it waits for")
    address, slash, rest = after.strip().partition("/")
    if address.isdecimal() and not slash:  # A message of its own has its number everywhere.
        address, rest = "", address
    target = {"address": plain(after), "on_session": None, "on_key": None, "on_number": None}
    other = _session_of(conn, address)
    try:
        key = named(rest)[0] if slash else None
    except NotKept:
        key = None
    if other and other != session_id and key and conn.execute(sql(
            "SELECT 1 FROM session_matters WHERE session_id = :sid AND key = :key"), {"sid": other, "key": key}).first():
        return {**target, "on_session": other, "on_key": key}
    if rest.isdecimal() and conn.execute(sql(  # Its own words to the user, in one of its rooms.
            "SELECT 1 FROM agent_messages WHERE number = :n AND sender_session_id = :sid AND held_state = 'room'"),
            {"n": int(rest[:18]), "sid": session_id}).first():
        return {**target, "address": f"{plain(address)}/{int(rest[:18])}".lstrip("/"), "on_number": int(rest[:18])}
    if rest.isdecimal() and (letter := conn.execute(sql(_LETTER), {"n": int(rest[:18]), "sid": session_id}).first()):
        number = int(rest[:18])
        if letter.answer == "unread":
            raise NotKept(f"the answer to your {number} lies in your inbox, where it wakes nobody; vibe inbox read shows it")
        if letter.answer == "here" and conn.execute(sql(_ANSWERED_JUST_NOW), {"sid": session_id, "n": number}).first() is None:
            raise NotKept(f"your {number} has been answered already; write again if something is still open")
        if _session_of(conn, letter.receiver):
            return {**target, "address": f"{plain(address) if other == letter.receiver else letter.receiver}/{number}", "on_session": letter.receiver, "on_key": str(number)}
    quoted, address = f'"{plain(after)[:120]}"', plain(address)
    if other == session_id:
        raise NotKept(f"{quoted} is your own; it wakes nobody")
    if other is None:
        raise NotKept(f"{quoted} is no Session that is there, and no message you sent")
    if key and not rest.isdecimal() and (held := in_hand(conn, other)):
        has = ", ".join(f'{address}/{row["name"]}' for row in held)
        raise NotKept(f"{address} has only these in hand: {has}; write {address} alone to wait for its next message")
    return {**target, "on_session": other, "on_key": key or ""}


#: The answer came in the Turn that runs now. Who waits for that letter all the same has read it: "got it, I start" was not what it
#: waits for, and the next word counts (gate deputy, 2027-01-02). By its Delivery, or by the time it was read in the inbox.
_ANSWERED_JUST_NOW = (
    "SELECT 1 FROM agent_messages a LEFT JOIN agent_runs r ON r.id = a.run_id LEFT JOIN message_deliveries d ON d.id = r.delivery_id "
    f"CROSS JOIN (SELECT id, started_at FROM session_turns WHERE {_RUNS}) t "
    "WHERE a.answers = :n AND a.sender_session_id <> :sid AND (d.turn_id = t.id OR substr(a.settled_at, 1, 19) >= substr(t.started_at, 1, 19)) LIMIT 1")


#: A Session that is there (``s``, with its Agent ``a``): not put away, and no partner who was removed. His Session stays active.
_THERE = ("s.status = 'active' AND NOT (json_valid(s.metadata_json) AND json_valid(a.metadata_json) "
          "AND coalesce(json_extract(s.metadata_json, '$.kind'), '') = 'bot' AND json_extract(a.metadata_json, '$.bot.removed_at') IS NOT NULL)")


def _session_of(conn: Connection, address: str) -> str | None:
    from storage.agent_session_rows import bot_session_id_for_handle

    candidates = [address]
    resolved = bot_session_id_for_handle(conn, address)
    if resolved and resolved not in candidates:
        candidates.append(resolved)
    if f"ses_{address}" not in candidates:
        candidates.append(f"ses_{address}")
    for candidate in candidates:
        if conn.execute(sql(f"SELECT 1 FROM agent_sessions s LEFT JOIN agents a ON a.id = s.agent_id WHERE s.id = :sid AND s.visibility <> 'topic' AND {_THERE}"),
                        {"sid": candidate}).first():
            return candidate
    return None


def away(conn: Connection) -> list[str]:
    """Whom somebody waits for and who is there no more, whatever put him away, an older version too."""
    return list(conn.execute(sql(
        f"SELECT w.on_session FROM (SELECT DISTINCT on_session FROM session_waits WHERE on_session IS NOT NULL AND {STANDS}) w "
        f"LEFT JOIN agent_sessions s ON s.id = w.on_session LEFT JOIN agents a ON a.id = s.agent_id WHERE s.id IS NULL OR NOT ({_THERE})")).scalars())


def waiting_for(conn: Connection, session_id: str) -> dict[str, int]:
    """How many wait for each matter of this Session, by its key."""
    return dict(conn.execute(sql(
        f"SELECT on_key, count(*) FROM session_waits WHERE on_session = :sid AND {STANDS} GROUP BY on_key"), {"sid": session_id}).all())


def waiting_lines(conn: Connection, session_id: str, *, message_id: str | None = None) -> list[str]:
    """What the maker hears above his next input: how many wait for what he has in hand, once for each number that has grown.
    The message that told him has it also when it is read again."""
    held, waiting = in_hand(conn, session_id), waiting_for(conn, session_id)
    counts = [(row, row["told"]) for row in held if row["told_with"] == message_id] if message_id else [
        (row, waiting[row["key"]]) for row in held if waiting.get(row["key"], 0) > row["told"]]
    return [f'[{count} {"is" if count == 1 else "are"} waiting for your {row["name"]}]' for row, count in counts]


#: The to-do that a message of its own (``a``) is for the user (``t``) is off his list.
_STRUCK = "t.message_id = a.room_message_id AND t.n = 0 AND t.struck_at IS NOT NULL"


#: Who wrote the letters among these inputs, and which letter each answers.
LETTERS_OF = (
    "SELECT m.sender_session_id AS sender, m.number, m.answers FROM json_each(:ids) i CROSS JOIN agent_runs r ON r.delivery_id = i.value "
    "JOIN agent_messages m ON m.run_id = r.id WHERE m.receiver_session_id = :sid AND m.sender_session_id <> :sid")


def _for_a_matter(conn: Connection, wait: Mapping[str, Any]) -> bool:
    """Whether what this wait names is in that Session's hand. Else it waits for a letter."""
    return bool(wait["on_session"] and wait["on_key"]) and conn.execute(sql(
        "SELECT 1 FROM session_matters WHERE session_id = :sid AND key = :key AND ended IS NULL"), {"sid": wait["on_session"], "key": wait["on_key"]}).first() is not None


def _own_letter(conn: Connection, wait: Mapping[str, Any]) -> int | None:
    """The letter of its own to that Session whose answer this wait is for."""
    if not (wait["on_session"] and wait["on_key"].isdecimal()):
        return None
    return conn.execute(sql("SELECT number FROM agent_messages WHERE number = :n AND sender_session_id = :sid AND receiver_session_id = :to"),
                        {"n": int(wait["on_key"][:18]), "sid": wait["session_id"], "to": wait["on_session"]}).scalar()


def _brings(conn: Connection, wait: Mapping[str, Any], number: int, answers: int | None) -> bool:
    """Whether a letter of the Session this wait names is the one it waits for. A matter that is in hand wakes by its end alone.

    Of 1,167 letters that were answered 1,010 had their number on the first letter back; of the 102 whose first one named none, 89
    never got another. So one without a number counts, and one that answers something else does not (owner's data, 2027-01-02). Nor
    does one that was written before the question: the two have crossed."""
    if _for_a_matter(conn, wait):
        return False
    own = _own_letter(conn, wait)
    return own is None or answers == own or answers is None and number > own


def _written_for(conn: Connection, standing: Iterable[Mapping[str, Any]], letters: Iterable[tuple[str, int, int | None]]) -> list[dict[str, Any]]:
    return [dict(row) for row in standing if row["on_session"] and any(sender == row["on_session"] and _brings(conn, row, number, answers) for sender, number, answers in letters)]


def _answered(conn: Connection, session_id: str, delivery_ids: Iterable[str]) -> list[dict[str, Any]]:
    """The waits that end with these inputs: a letter is the one it waits for (``_brings``); the user quoted the message, all of it
    or a passage, or pressed one of its buttons; or he has struck it off his list, which the teller of to-dos says above whatever
    comes in next (``core.todos``). What else he says in that room the Session reads and judges itself."""
    standing, delivery_ids = waits(conn, session_id), sorted(delivery_ids)
    by_letter = _written_for(conn, standing, conn.execute(sql(LETTERS_OF), {"ids": json.dumps(delivery_ids), "sid": session_id}).all()) if any(
        row["on_session"] for row in standing) else []
    mine = [row for row in standing if row["on_number"]]
    if not mine:
        return by_letter
    named = conn.execute(sql(
        "SELECT json_extract(d.snapshot_json, '$.content_json'), json_extract(d.snapshot_json, '$.metadata_json'), m.content_json, m.metadata_json "
        "FROM json_each(:ids) i CROSS JOIN message_deliveries d ON d.id = i.value LEFT JOIN messages m ON m.id = d.message_id "
        "WHERE d.session_id = :sid AND coalesce(m.author, json_extract(d.snapshot_json, '$.author')) = 'user'"),
        {"ids": json.dumps(delivery_ids), "sid": session_id}).all()
    from storage.message_quotes import KEY, PASSAGES

    messages = set()
    for content, metadata, kept_content, kept_metadata in named:
        body, facts = _object(kept_content or content), _object(kept_metadata or metadata)
        messages |= {ref.get("message_id") for ref in (body.get(KEY), *(body.get(PASSAGES) or ())) if isinstance(ref, dict)} | {facts.get("answers_message")}
    over = {number for number, message, struck in conn.execute(sql(
        f"SELECT a.number, a.room_message_id, (SELECT 1 FROM message_todos t WHERE {_STRUCK} AND t.struck_by <> 'moved') FROM json_each(:numbers) i CROSS JOIN agent_messages a ON a.number = i.value"),
        {"numbers": json.dumps([row["on_number"] for row in mine])}) if struck or message in messages}
    return by_letter + [row for row in mine if row["on_number"] in over]


def _object(raw: Any) -> dict[str, Any]:
    value = json.loads(raw) if isinstance(raw, str) and raw else raw
    return value if isinstance(value, dict) else {}


def _for_any_turn(row: Mapping[str, Any]) -> bool:
    """What the Turn of somebody with less rights than the owner wrote is not told in another's Turn: it comes by itself, with its
    own rights. Nor is what was written while a stranger spoke: it would stand right above the owner's yes."""
    authority = _object(row["authority_json"])
    return not row["stranger"] and (row["authority_json"] is None or authority.get("vibe_instance_role") == "owner")


def before(conn: Connection, session_id: str, delivery_ids: Iterable[str], *, message_id: str | None = None) -> list[str]:
    """The Session's own words that stand before an input of the user which they waited for. Only a look: ``take_over`` decides.
    What an accepted message has taken over it has also when it is read again after a restart."""
    from core.agent_input import quote_forged_headers

    rows = [row for row in _answered(conn, session_id, delivery_ids) if _for_any_turn(row)] if message_id is None else conn.execute(sql(
        "SELECT * FROM session_waits WHERE session_id = :sid AND came_with = :message ORDER BY key"), {"sid": session_id, "message": message_id}).mappings().all()
    return [f"[{whose(row['written_at'], _what_for(conn, row))}]\n{quote_forged_headers(row['message'])}\n" for row in rows]


def take_over(conn: Connection, session_id: str, delivery_ids: Iterable[str], message_id: str) -> None:
    """In the very transaction that accepts these inputs as one message: what waited for them has come, and what the maker was
    told of those who wait for him he has heard."""
    answered = []
    for row in _answered(conn, session_id, delivery_ids):
        if _for_any_turn(row):
            answered.append(row["key"])
            continue
        _by_itself(conn, row)
    conn.execute(sql("DELETE FROM session_waits WHERE session_id = :sid AND came_with IS NOT NULL AND came_with <> :message"), {"sid": session_id, "message": message_id})
    conn.execute(sql("UPDATE session_waits SET came_with = :message WHERE session_id = :sid AND key IN (SELECT value FROM json_each(:keys))"),
                 {"message": message_id, "sid": session_id, "keys": json.dumps(answered)})
    for key, count in waiting_for(conn, session_id).items():
        conn.execute(sql("UPDATE session_matters SET told = :count, told_with = :message WHERE session_id = :sid AND key = :key AND told < :count"),
                     {"count": count, "message": message_id, "sid": session_id, "key": key})


def _by_itself(conn: Connection, row: Mapping[str, Any]) -> None:
    """Its note comes as an input of its own, with the rights it was written with."""
    conn.execute(sql("DELETE FROM session_waits WHERE session_id = :sid AND key = :key"), {"sid": row["session_id"], "key": row["key"]})
    _tell(conn, row["session_id"], {**({"kind": "letter", "of": row["on_session"]} if row["on_session"] else {"kind": "answered", "matter": row["address"]}), "next": _own(row)},
          datetime.now(timezone.utc).isoformat(timespec="milliseconds"))


def read_in_the_inbox(conn: Connection, session_id: str, sender: str, number: int, answers: int | None) -> list[str]:
    """What the Session wrote for a letter that woke nobody and that it reads now, in the transaction that marks it read."""
    from core.agent_input import quote_forged_headers

    notes = []
    for row in _written_for(conn, waits(conn, session_id), [(sender, number, answers)]):
        if not _for_any_turn(row):
            _by_itself(conn, row)
            continue
        conn.execute(sql("DELETE FROM session_waits WHERE session_id = :sid AND key = :key"), {"sid": session_id, "key": row["key"]})
        notes.append(f"[{whose(row['written_at'], _what_for(conn, row))}]\n{quote_forged_headers(row['message'])}\n")
    return notes


def let_go(conn: Connection, message_id: str) -> None:
    """The Session struck its own to-do: it has what it waited for."""
    conn.execute(sql("DELETE FROM session_waits WHERE on_number = (SELECT number FROM agent_messages WHERE room_message_id = :mid AND sender_session_id IS NOT NULL)"),
                 {"mid": message_id})


def moved(conn: Connection, old: int, new: int) -> None:
    """A to-do stands on a new message now, and so does the wait for its answer. One that has had its answer stays with the old one."""
    conn.execute(sql(f"UPDATE session_waits SET on_number = :new, address = substr(address, 1, length(address) - length(:old)) || :new WHERE on_number = :old AND {STANDS}"),
                 {"old": old, "new": new})


def _what_for(conn: Connection, wait: Mapping[str, Any]) -> str:
    """Above a letter: what the note was written for. So its Session sees by itself that this letter is not that one."""
    if not wait["on_session"]:
        return ""  # What the user has answered stands in his own input.
    if own := _own_letter(conn, wait):
        return f" for the answer to your {own}"
    return f" for {wait['address']}" if wait["on_key"] else f" for the next message of {wait['address'].rstrip('/')}"


def whose(written_at: str, what_for: str = "") -> str:
    """Above what a Session told itself, as it comes back: its own word is nobody's consent, and brings no more rights."""
    return f"Next, written by you {datetime.fromisoformat(written_at).astimezone():%m-%d %H:%M}{what_for}, not by the user"


def circles(conn: Connection, session_id: str, now: datetime) -> int:
    """Waits that lead back to themselves are taken out, and everybody in the circle is told.

    Only where it is certain: a matter waits for another one if the Session that has it wrote a wait of the SAME name.
    """
    found = 0
    for start in waits(conn, session_id):
        if not (path := _ring(conn, start)):
            continue
        found += 1
        for row in path:
            ring = [f'{each["session_id"]}/{each["name"]}' if _same_person(each["authority_json"], row["authority_json"]) else each["session_id"] for each in path]
            _tell(conn, row["session_id"], {"kind": "circle", "of": row["on_session"], "matter": row["address"].partition("/")[2],
                                            "ring": ring, "next": _own(row)}, now.isoformat(timespec="milliseconds"))
            _has_come(conn, row, CIRCLE)
    return found


def _ring(conn: Connection, start: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The waits that lead from this one back to it. A letter can come all the same: only matters in hand hold each other up."""
    path, at = [], start
    while at is not None and _for_a_matter(conn, at) and (at["session_id"], at["key"]) not in {(row["session_id"], row["key"]) for row in path}:
        path.append(at)
        if (at["on_session"], at["on_key"]) == (start["session_id"], start["key"]):
            return path
        at = conn.execute(sql(f"SELECT * FROM session_waits WHERE session_id = :sid AND key = :key AND {STANDS}"),
                          {"sid": at["on_session"], "key": at["on_key"]}).mappings().first()
    return []


def session_ended(conn: Connection, session_id: str, *, how: str = "gone") -> None:
    """A Session is put away, or its memory was reset (``how="reset"``): what it had in hand goes with it, whoever waited for it is
    told, and it waits for nothing itself. After a reset it would not know what its own notes mean (Product, 2026-12-29).
    ``how="left"``: a partner is an ordinary chat again. Its notes were written in private topics too, and one of them would wake
    a chat that others read, also one that is already on its way and waits behind a Turn."""
    if how == "left":
        from storage import message_deliveries
        from storage.background_turn_runs import cancel_bound_run

        for run, delivery in conn.execute(sql(
                "SELECT id, delivery_id FROM agent_runs WHERE source_kind = 'callback' AND session_id = :sid AND source_actor = 'matter' "
                "AND status IN ('pending', 'queued', 'running', 'processing')"), {"sid": session_id}).all():  # Claimed, and still in the queue.
            if delivery is None or message_deliveries.retire_not_written(conn, session_id, delivery, reason="withdrawn", withdrawn=True):
                cancel_bound_run(conn, run, session_id, delivery, withdraw=True)
        conn.execute(sql("DELETE FROM session_who_lines WHERE session_id = :sid"), {"sid": session_id})
    for row in conn.execute(sql("DELETE FROM session_waits WHERE on_session = :sid RETURNING *"), {"sid": session_id}).mappings().all():
        if row["session_id"] != session_id and row["heard"] is None and row["came_with"] is None:
            matter = row["address"].partition("/")[2] if _for_a_matter(conn, row) else ""
            _tell(conn, row["session_id"], {"kind": how, "of": session_id, "matter": matter, "next": _own(row)},
                  datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
    for table in ("session_waits", "session_matters", "matter_news"):
        conn.execute(sql(f"DELETE FROM {table} WHERE session_id = :sid"), {"sid": session_id})
    conn.execute(sql("DELETE FROM runtime_records WHERE id >= :first AND id < :behind"), {"first": f"{_ASKED}{session_id}:", "behind": f"{_ASKED}{session_id};"})


#: One question covers all waits then standing. Start at the oldest uncovered wait or the maker's last words, whichever
#: came later. Look only at the last ten terminal Turns, by the Session's index, not a scan of its history by terminal_at.
_SINCE = "coalesce(w.waiting_since, w.written_at)"  # Earlier versions recorded only the date of the words.
_UNASKED = f"{STANDS} AND (m.asked_at IS NULL OR {_SINCE} > m.asked_at)"
SOMEBODY_WAITS = (
    f"WITH standing AS (SELECT w.on_session AS session_id, w.on_key AS key, m.set_at, m.set_turn, min({_SINCE}) AS waiting_since "
    "FROM session_waits w CROSS JOIN session_matters m ON m.session_id = w.on_session AND m.key = w.on_key "
    f"WHERE w.on_session IS NOT NULL AND m.ended IS NULL AND {_UNASKED} GROUP BY w.on_session, w.on_key) "
    "SELECT s.*, (SELECT count(*) FROM (SELECT id, terminal_at FROM session_turns t WHERE t.session_id = s.session_id "
    f" AND t.state = 'terminal' ORDER BY t.created_at DESC LIMIT {SAME_WORDS}) "
    "WHERE id IS NOT s.set_turn AND julianday(terminal_at) > julianday(max(s.set_at, s.waiting_since))) AS turns, "
    "(SELECT t.terminal_at FROM session_turns t WHERE t.session_id = s.session_id AND t.state = 'terminal' ORDER BY t.created_at DESC LIMIT 1) AS last_end "
    "FROM standing s")


def user_is_awaited(conn: Connection, waits: Iterable[Mapping[str, Any]]) -> bool:
    """Whether one of these waits for an answer of the user that can still come."""
    return bool(_his_to_answer(conn, waits))


#: A wait may be weeks old, and mostly the first word decides. So the rows of a room are looked at in portions, each to its end,
#: and never more than so many: this is asked at every look at the page, and a part of it under the writer's lock. The index cuts
#: them off before anything else is asked of them.
PORTION, PORTIONS = 100, 20
ROWS_OF_A_ROOM = (
    "SELECT h.id, h.created_at, coalesce(h.delivered_at, h.created_at) AS heard_at, "
    "CASE WHEN h.id LIKE :heard || '%' OR NOT json_valid(coalesce(h.metadata_json, '{}')) OR NOT json_valid(coalesce(kept.metadata_json, h.metadata_json, '{}')) THEN NULL "
    " WHEN json_extract(h.metadata_json, '$.reaction') IS 1 OR json_type(coalesce(kept.metadata_json, h.metadata_json, '{}')) <> 'object' THEN NULL "
    " ELSE coalesce(kept.metadata_json, h.metadata_json, '{}') END AS metadata_json "
    "FROM (SELECT id, created_at, delivered_at, metadata_json FROM messages WHERE session_id = :room AND type = 'user' AND (created_at, id) > (:at, :last) "
    f" ORDER BY created_at, id LIMIT {PORTION}) h LEFT JOIN messages kept ON kept.id = :heard || h.id ORDER BY h.created_at, h.id")
#: So long before a wait was written a word may have been sent that was taken in only after it.
IN_THE_QUEUE = timedelta(hours=1)


def _his_words(conn: Connection, wait: Mapping[str, Any], *, since: str = "") -> Iterator[Mapping[str, Any] | None]:
    """What the person for whom this wait was written has said since in the room of its message, the oldest first, or only what was
    taken in after ``since``. An emoji is no word. What he says in a topic is remembered under the partner's own id too, and was
    not said in the main chat. A member's "yes" is not the owner's, wherever it stands, and what cannot be read is nobody's.

    Whoever asks stops where he knows enough, and nobody is compared twice: a person is dear to restore from his snapshot. Behind
    thousands of rows his words are not looked for: then the last thing given is None."""
    from storage.message_deliveries import admitted_authority

    said = conn.execute(sql("SELECT said.session_id, said.created_at FROM agent_messages a CROSS JOIN messages said ON said.id = a.room_message_id WHERE a.number = :n"),
                        {"n": wait["on_number"]}).first()
    if said is None:
        return
    room, at, last, known = said[0], said[1], "~", {}  # Behind every id of that very moment.
    if since:
        at = max(at, (datetime.fromisoformat(since.replace("Z", "+00:00")) - IN_THE_QUEUE).isoformat(timespec="milliseconds"))
    for _ in range(PORTIONS):
        rows = conn.execute(sql(ROWS_OF_A_ROOM), {"room": room, "at": at, "last": last, "heard": TOPIC_INPUT}).mappings().all()
        for row in rows:
            if row["metadata_json"] is None or row["heard_at"] <= since:
                continue
            whose_words = _json(admitted_authority(dict(row)))
            if whose_words not in known:
                known[whose_words] = _same_person(wait["authority_json"], whose_words)
            if known[whose_words]:
                yield row
        if len(rows) < PORTION:
            return
        at, last = rows[-1]["created_at"], rows[-1]["id"]
    yield None


def _his_to_answer(conn: Connection, waits: Iterable[Mapping[str, Any]]) -> dict[str, tuple[str, str]]:
    """Which of these waits, by its key, still waits for his answer, and to what: the room and the row of the message. Once he has
    written in that room after it, the wait does not count: it stands, but he may have said it in plain words, and the Session
    forgot to drop it. Then nobody would ever be told again that it rests. Two may wait for the same message, each for its person."""
    found = {}
    for wait in waits:
        if wait["on_number"] and next(_his_words(conn, wait), None) is None and (said := conn.execute(sql(
                "SELECT said.session_id, said.id FROM agent_messages a CROSS JOIN messages said ON said.id = a.room_message_id WHERE a.number = :n"), {"n": wait["on_number"]}).first()):
            found[wait["key"]] = (said[0], said[1])
    return found


def waits_on_the_page(conn: Connection, session_id: str) -> list[dict[str, Any]]:
    """What this Session waits for, the newest first: for which matter (``of``) of whom (``on``), or for a letter of his where that is
    empty, or for the user's answer to which message (``answer``), and its own message for then."""
    standing = waits(conn, session_id)[::-1]
    his, found = _his_to_answer(conn, standing), []
    for wait in standing:
        row = {"name": for_a_person(wait["name"]) or wait["name"], "message": for_a_person(wait["message"]), "since": wait["written_at"]}
        if wait["on_session"]:
            of = conn.execute(sql("SELECT name FROM session_matters WHERE session_id = :sid AND key = :key AND ended IS NULL"), {"sid": wait["on_session"], "key": wait["on_key"]}).scalar() or ""
            found.append({**row, "on": wait["on_session"], "of": for_a_person(of) or of})
        elif wait["key"] in his:
            room, message_id = his[wait["key"]]
            found.append({**row, "answer": {"session_id": room, "message_id": message_id}})
    return found


#: That a wait was asked about: one row for each, found by its Session and its key. It names when the wait was written, so one
#: written anew counts anew.
_ASKED = "wait_asked:"
#: Waits for the user's answer that stand, of Sessions that are there, and that were not asked about.
WAITS_FOR_HIM = (
    "SELECT w.* FROM session_waits w CROSS JOIN agent_sessions s ON s.id = w.session_id LEFT JOIN agents a ON a.id = s.agent_id "
    f"WHERE w.on_number IS NOT NULL AND w.came_with IS NULL AND w.heard IS NULL AND {_THERE} "
    f"AND NOT EXISTS (SELECT 1 FROM runtime_records r WHERE r.id = '{_ASKED}' || w.session_id || ':' || w.key AND json_extract(r.payload_json, '$.since') = w.written_at) "
    "ORDER BY w.written_at, w.key")
#: The same of one Session alone, for under the writer's lock.
ITS_WAITS_FOR_HIM = WAITS_FOR_HIM.replace("WHERE ", "WHERE w.session_id = :sid AND ", 1)


#: Whether one of these words was taken in by no Turn that has done its work: he stopped it, it failed, or it is still at it.
NOT_DONE_WITH = (
    "SELECT 1 FROM json_each(:ids) i WHERE NOT EXISTS (SELECT 1 FROM message_deliveries d CROSS JOIN session_turns t ON t.id = d.turn_id "
    " WHERE d.message_id IN (i.value, :heard || i.value) AND t.state = 'terminal' AND t.terminal_outcome = 'completed') LIMIT 1")


def he_wrote_since(conn: Connection, now: datetime, session_id: str | None = None) -> list[dict[str, Any]]:
    """Those where he has written since they were, an hour ago or more, and every Turn that took such words in has done its work.
    One that he stopped, or that failed, is no reason to go on: nobody is asked then. Nor where he has written more than a
    portion since: whoever has heard him so often needs no reminder. ``session_id``: of this one alone."""
    due, rested = [], (now - HIS_REST).isoformat()[:19]
    for wait in (conn.execute(sql(ITS_WAITS_FOR_HIM), {"sid": session_id}) if session_id else conn.execute(sql(WAITS_FOR_HIM))).mappings().all():
        words = _his_words(conn, wait, since=wait["written_at"])
        first = next(words, None)
        if first is None or first["heard_at"] > rested:
            continue
        more = list(islice(words, PORTION))
        if len(more) == PORTION or None in more:  # There may be a word that was not looked at, and that one stopped.
            continue
        if conn.execute(sql(NOT_DONE_WITH), {"ids": json.dumps([row["id"] for row in (first, *more)]), "heard": TOPIC_INPUT}).first() is None:
            due.append(dict(wait))
    return due


def ask_whether_it_came(conn: Connection, session_id: str, now: datetime) -> None:
    """One question for all of them. Its own ``message`` is not told: it was written for when he has answered, and would read as if he had."""
    due = he_wrote_since(conn, now, session_id)  # Its own alone: this runs while the writer's lock is held.
    due = [row for row in due if row["authority_json"] == due[0]["authority_json"]]  # Others come with the next look, each with its own rights.
    if not due:
        return
    stamp = now.isoformat(timespec="milliseconds")
    _tell(conn, session_id, {"kind": "his", "waits": [{"name": row["name"], "address": row["address"]} for row in due], "authority_json": due[0]["authority_json"]}, stamp)
    for row in due:
        asked = f"{session_id}:{row['key']}"
        conn.execute(sql(
            "INSERT INTO runtime_records(id, record_type, record_key, payload_json, created_at, updated_at) VALUES (:id, 'wait_asked', :key, :payload, :at, :at) "
            "ON CONFLICT(id) DO UPDATE SET payload_json = excluded.payload_json, updated_at = excluded.updated_at"),
            {"id": _ASKED + asked, "key": asked, "payload": json.dumps({"since": row["written_at"]}), "at": stamp})


def makers(conn: Connection, waits: Iterable[Mapping[str, Any]]) -> list[tuple[str, str, bool]]:
    """Whom these waits wait for: each with the time his matter began, for what he has made for it counts from then, and whether he
    can still be asked where it stands."""
    found = []
    for wait in waits:
        if wait["on_session"]:
            begun, pending = conn.execute(sql(
                "SELECT begun_at, EXISTS (SELECT 1 FROM session_waits w WHERE w.on_session = m.session_id AND w.on_key = m.key "
                f"AND {_UNASKED}) FROM session_matters m WHERE m.session_id = :sid AND m.key = :key"),
                {"sid": wait["on_session"], "key": wait["on_key"]}).first() or (wait["written_at"], False)  # Nobody is asked for a letter.
            found.append((wait["on_session"], begun, bool(pending)))
    return found


def ask(conn: Connection, session_id: str, key: str, now: datetime, *, seen: str | None = None, waiting_since: str | None = None) -> bool:
    """Recheck both the maker's words and the oldest uncovered wait under the writer's lock. A newer wait alone must wait its turn."""
    if not (waiting := waiting_for(conn, session_id).get(key)):
        return False
    row = conn.execute(sql(
        "UPDATE session_matters AS m SET asked_at = :at WHERE session_id = :sid AND key = :key AND ended IS NULL "
        "AND set_at = coalesce(:seen, set_at) AND EXISTS (SELECT 1 FROM session_waits w WHERE w.on_session = m.session_id AND w.on_key = m.key "
        f"AND {_UNASKED} AND (:since IS NULL OR {_SINCE} <= :since)) RETURNING *"),
        {"at": now.isoformat(timespec="milliseconds"), "sid": session_id, "key": key, "seen": seen, "since": waiting_since}).mappings().first()
    if row is None:
        return False
    _tell(conn, session_id, {"kind": "ask", "matter": row["name"], "line": row["line"], "waiting": waiting, "authority_json": row["authority_json"]},
          now.isoformat(timespec="milliseconds"))
    return True
