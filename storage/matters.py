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
import json
import logging
from typing import Any, Iterable, Iterator, Mapping
import unicodedata

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection

logger = logging.getLogger(__name__)

#: Characters of a name, of a line, and of what a Session tells itself; and so many of each at once.
LONGEST_NAME, LONGEST_LINE, LONGEST_MESSAGE, MOST = 80, 280, 4000, 20
#: Whoever is waited for most is never idle: a Watch of his always stands (counted, 2026-12-29). So he is asked after so many
#: of his own Turns too, in which the words about the matter stayed the same.
SAME_WORDS = 10
#: So long a maker who does nothing is left alone. He is asked once, and what he wrote a moment ago is no news to anybody.
REST = timedelta(minutes=30)
HOWS = ("done", "dropped")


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


class WrongName(NotKept):
    """It waits for something that is not there: worth one more step at once, for nobody would ever wake it."""


@dataclass(frozen=True)
class End:
    key: str
    name: str
    how: str
    words: str


def named(name: Any) -> tuple[str, str]:
    """The key a name is found by, and the name as it is shown. Spaces and capitals do not matter."""
    shown = " ".join(unicodedata.normalize("NFC", str(name)).split())
    if not shown or not shown.isprintable():
        raise NotKept("it has no name")
    if len(shown) > LONGEST_NAME:
        raise NotKept(f"its name is longer than {LONGEST_NAME} characters")
    return shown.casefold(), shown


def _line(words: Any) -> str:
    line = "".join(c for c in " ".join(str(words).split()) if c.isprintable())
    return line if len(line) <= LONGEST_LINE else line[:LONGEST_LINE - 1] + "…"


def in_hand(conn: Connection, session_id: str) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql(
        "SELECT * FROM session_matters WHERE session_id = :sid AND ended IS NULL ORDER BY begun_at, key"), {"sid": session_id}).mappings()]


def hold(conn: Connection, session_id: str, turn_id: str, doing: Mapping[str, Any], now: datetime) -> list[str]:
    """Take what the slip says is in hand; returns what was not kept, as lines. What is not named stands as it did.

    What has ended goes to everybody who waits for it. If nobody does, whoever had asked for that work hears of it once,
    unless he has had a word since.
    """
    told, stamp = [], now.isoformat(timespec="milliseconds")
    held = {row["key"]: row for row in in_hand(conn, session_id)}
    for name, value in doing.items():
        try:
            key, shown = named(name)
            old = held.get(key)
            if (end := _end(key, old["name"] if old else shown, value)) and old is None and _is_over(conn, session_id, key):
                continue  # Said again by habit: everybody has heard it.
            if end:
                _finish(conn, session_id, end, old, _asked_by(conn, turn_id) if old is None else old["begun_by"], stamp)
                held.pop(key, None)
            elif not isinstance(value, str):
                raise NotKept('write one line, or {"done": "…"} or {"dropped": "…"}')
            elif old is not None:
                if (line := _line(value)) != old["line"]:
                    conn.execute(sql("UPDATE session_matters SET line = :line, set_at = :at, set_turn = :turn WHERE session_id = :sid AND key = :key"),
                                 {"line": line, "at": stamp, "turn": turn_id, "sid": session_id, "key": key})
            elif len(held) >= MOST:
                raise NotKept(f"you have {MOST} matters in hand already; end one with done or dropped")
            else:
                held[key] = {"key": key, "name": shown}
                conn.execute(sql(  # One that ended under this name before gives way.
                    "INSERT OR REPLACE INTO session_matters(session_id, key, name, line, set_at, set_turn, begun_at, begun_by) "
                    "VALUES (:sid, :key, :name, :line, :at, :turn, :at, :by)"),
                    {"sid": session_id, "key": key, "name": shown, "line": _line(value), "at": stamp, "turn": turn_id, "by": _asked_by(conn, turn_id)})
        except NotKept as why:
            told.append(f'"{str(name)[:LONGEST_NAME]}" in doing was not kept: {why}.')
    return told


def _end(key: str, shown: str, value: Any) -> End | None:
    if value is None:
        return End(key, shown, "dropped", "")
    if isinstance(value, Mapping) and len(value) == 1 and (how := next(iter(value))) in HOWS and isinstance(value[how], (str, type(None))):
        return End(key, shown, how, _line(value[how] or ""))
    return None


def _is_over(conn: Connection, session_id: str, key: str) -> bool:
    return conn.execute(sql("SELECT 1 FROM session_matters WHERE session_id = :sid AND key = :key AND ended IS NOT NULL"),
                        {"sid": session_id, "key": key}).first() is not None


def _asked_by(conn: Connection, turn_id: str) -> str | None:
    """The Session whose letter or Run began this Turn. A person hears of his work from the Session itself, with ``vibe send``."""
    return conn.execute(sql(
        "SELECT r.source_actor FROM session_turns t JOIN agent_runs r ON r.delivery_id = t.initial_delivery_id "
        "JOIN agent_sessions s ON s.id = r.source_actor WHERE t.id = :turn AND r.source_kind = 'agent' AND r.source_actor <> t.session_id"),
        {"turn": turn_id}).scalar()


def _finish(conn: Connection, session_id: str, end: End, old: Mapping[str, Any] | None, asked_by: str | None, stamp: str) -> None:
    # It stays to be found: somebody may be writing just now that he waits for it.
    conn.execute(sql("INSERT OR REPLACE INTO session_matters(session_id, key, name, line, set_at, begun_at, ended) VALUES (:sid, :key, :name, :line, :at, :begun, :how)"),
                 {"sid": session_id, "key": end.key, "name": end.name, "line": end.words, "at": stamp, "begun": old["begun_at"] if old else stamp, "how": end.how})
    conn.execute(sql("DELETE FROM session_matters WHERE session_id = :sid AND ended IS NOT NULL AND key NOT IN ("
                     " SELECT key FROM session_matters WHERE session_id = :sid AND ended IS NOT NULL ORDER BY set_at DESC, key LIMIT :most)"),
                 {"sid": session_id, "most": MOST})
    waiting = conn.execute(sql("DELETE FROM session_waits WHERE on_session = :sid AND on_key = :key RETURNING *"),
                           {"sid": session_id, "key": end.key}).mappings().all()
    facts = {"kind": end.how, "of": session_id, "matter": end.name, "words": end.words}
    for wait in waiting:
        _tell(conn, wait["session_id"], {**facts, "next": _own(wait)}, stamp)
    if not waiting and end.how == "done" and asked_by and not _has_heard(conn, session_id, asked_by, old["begun_at"] if old else None, stamp):
        _tell(conn, asked_by, {**facts, "kind": "nobody_waits"}, stamp)


def _has_heard(conn: Connection, session_id: str, asked_by: str, since: str | None, stamp: str) -> bool:
    """Whether the maker has written to whoever asked since the matter began. One that began and ended in the same Turn: since that Turn began."""
    since = since or conn.execute(sql("SELECT max(started_at) FROM session_turns WHERE session_id = :sid AND state = 'active'"), {"sid": session_id}).scalar() or stamp
    return conn.execute(sql(
        "SELECT 1 FROM agent_messages WHERE sender_session_id = :sid AND receiver_session_id = :to AND substr(created_at, 1, 23) >= substr(:since, 1, 23) LIMIT 1"),
        {"sid": session_id, "to": asked_by, "since": since}).first() is not None


def _own(wait: Mapping[str, Any]) -> dict[str, Any]:
    return {key: wait[key] for key in ("name", "message", "written_at", "authority_json")}


def _tell(conn: Connection, session_id: str, facts: Mapping[str, Any], stamp: str) -> None:
    conn.execute(sql("INSERT INTO matter_news(session_id, facts_json, created_at) VALUES (:sid, :facts, :at)"),
                 {"sid": session_id, "facts": json.dumps(facts, ensure_ascii=False), "at": stamp})


def waits(conn: Connection, session_id: str) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql(
        "SELECT * FROM session_waits WHERE session_id = :sid AND came_with IS NULL ORDER BY written_at, key"), {"sid": session_id}).mappings()]


def wait(conn: Connection, session_id: str, name: Any, plan: Any, now: datetime, *, authority: Mapping[str, Any] | None = None) -> None:
    """Set, change or drop one wait. Named again it keeps what is not said anew; null drops it."""
    key, shown = named(name)
    old = next((row for row in waits(conn, session_id) if row["key"] == key), None)
    if plan is None:
        conn.execute(sql("DELETE FROM session_waits WHERE session_id = :sid AND key = :key"), {"sid": session_id, "key": key})
        return
    if not isinstance(plan, Mapping):
        raise NotKept("write what it waits for and your message")
    message = plan.get("message", old["message"] if old else None)
    if not isinstance(message, str) or not message.strip():
        raise NotKept("it has no message")
    if len(message) > LONGEST_MESSAGE:
        raise NotKept(f"its message is longer than {LONGEST_MESSAGE} characters")
    if old is None and len(waits(conn, session_id)) >= MOST:
        raise NotKept(f"you wait for {MOST} things already; drop one with null")
    if "after" in plan or old is None:
        target = _target(conn, session_id, plan.get("after"))
    else:
        target = {column: old[column] for column in ("address", "on_session", "on_key", "on_number")}
    conn.execute(sql(
        "INSERT INTO session_waits(session_id, key, name, message, address, on_session, on_key, on_number, written_at, authority_json) "
        "VALUES (:sid, :key, :name, :message, :address, :on_session, :on_key, :on_number, :at, :authority) "
        "ON CONFLICT(session_id, key) DO UPDATE SET message = excluded.message, address = excluded.address, on_session = excluded.on_session, "
        "on_key = excluded.on_key, on_number = excluded.on_number, written_at = excluded.written_at, authority_json = excluded.authority_json, came_with = NULL"),
        {"sid": session_id, "key": key, "name": old["name"] if old else shown, "message": message, **target,
         "at": now.isoformat(timespec="milliseconds"), "authority": json.dumps(authority) if authority else None})
    if target["on_session"] and (over := conn.execute(sql(  # It ended while this was being written: it comes back at once.
            "SELECT name, line, ended FROM session_matters WHERE session_id = :sid AND key = :key AND ended IS NOT NULL"),
            {"sid": target["on_session"], "key": target["on_key"]}).mappings().first()):
        mine = conn.execute(sql("DELETE FROM session_waits WHERE session_id = :sid AND key = :key RETURNING *"), {"sid": session_id, "key": key}).mappings().one()
        _tell(conn, session_id, {"kind": over["ended"], "of": target["on_session"], "matter": over["name"], "words": over["line"], "next": _own(mine)},
              now.isoformat(timespec="milliseconds"))


def check(conn: Connection, session_id: str, name: Any, plan: Any) -> None:
    """Whether it could be kept as it is written. Only a look."""
    if isinstance(plan, Mapping) and ("after" in plan or named(name)[0] not in {row["key"] for row in waits(conn, session_id)}):
        _target(conn, session_id, plan.get("after"))


def _target(conn: Connection, session_id: str, after: Any) -> dict[str, Any]:
    """What ``after`` names: a matter another Session has in hand, or a message of its own to the user."""
    if not isinstance(after, str) or not after.strip():
        raise WrongName("it does not say what it waits for")
    address, slash, rest = after.strip().partition("/")
    target = {"address": after.strip(), "on_session": None, "on_key": None, "on_number": None}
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
        return {**target, "on_number": int(rest[:18])}
    quoted = json.dumps(after.strip()[:120], ensure_ascii=False)
    if other == session_id:
        raise WrongName(f"{quoted} is your own; it wakes nobody")
    if other is None:
        raise WrongName(f"{quoted} is neither a matter of another Session nor a message you sent the user")
    has = ", ".join(f'{address}/{row["name"]}' for row in in_hand(conn, other))
    raise WrongName(f"{address} has {f'only these in hand: {has}' if has else 'nothing in hand by name; write to it instead'}")


def _session_of(conn: Connection, address: str) -> str | None:
    for candidate in (address, f"ses_{address}"):
        if conn.execute(sql("SELECT 1 FROM agent_sessions WHERE id = :sid AND status = 'active' AND visibility <> 'topic'"), {"sid": candidate}).first():
            return candidate
    return None


def waiting_for(conn: Connection, session_id: str) -> dict[str, int]:
    """How many wait for each matter of this Session, by its key."""
    return dict(conn.execute(sql(
        "SELECT on_key, count(*) FROM session_waits WHERE on_session = :sid AND came_with IS NULL GROUP BY on_key"), {"sid": session_id}).all())


def waiting_lines(conn: Connection, session_id: str, *, message_id: str | None = None) -> list[str]:
    """What the maker hears above his next input: how many wait for what he has in hand, once for each number that has grown.
    The message that told him has it also when it is read again."""
    held, waiting = in_hand(conn, session_id), waiting_for(conn, session_id)
    counts = [(row, row["told"]) for row in held if row["told_with"] == message_id] if message_id else [
        (row, waiting[row["key"]]) for row in held if waiting.get(row["key"], 0) > row["told"]]
    return [f'[{count} {"is" if count == 1 else "are"} waiting for your {row["name"]}]' for row, count in counts]


def _answered(conn: Connection, session_id: str, delivery_ids: Iterable[str]) -> list[dict[str, Any]]:
    """The waits that end with these inputs: the user quoted the message, all of it or a passage, or pressed one of its buttons;
    or he has struck it off his list, which the teller of to-dos says above whatever comes in next (``core.todos``). What else he
    says in that room the Session reads and judges itself."""
    mine = [row for row in waits(conn, session_id) if row["on_number"]]
    if not mine:
        return []
    named = conn.execute(sql(
        "SELECT json_extract(d.snapshot_json, '$.content_json'), json_extract(d.snapshot_json, '$.metadata_json'), m.content_json, m.metadata_json "
        "FROM json_each(:ids) i CROSS JOIN message_deliveries d ON d.id = i.value LEFT JOIN messages m ON m.id = d.message_id "
        "WHERE d.session_id = :sid AND coalesce(m.author, json_extract(d.snapshot_json, '$.author')) = 'user'"),
        {"ids": json.dumps(sorted(delivery_ids)), "sid": session_id}).all()
    from storage.message_quotes import KEY, PASSAGES

    messages = set()
    for content, metadata, kept_content, kept_metadata in named:
        body, facts = _object(kept_content or content), _object(kept_metadata or metadata)
        messages |= {ref.get("message_id") for ref in (body.get(KEY), *(body.get(PASSAGES) or ())) if isinstance(ref, dict)} | {facts.get("answers_message")}
    over = {number for number, message, struck in conn.execute(sql(
        "SELECT a.number, a.room_message_id, (SELECT 1 FROM message_todos t WHERE t.message_id = a.room_message_id AND t.n = 0 "
        " AND t.struck_at IS NOT NULL AND t.struck_by <> 'moved') FROM json_each(:numbers) i CROSS JOIN agent_messages a ON a.number = i.value"),
        {"numbers": json.dumps([row["on_number"] for row in mine])}) if struck or message in messages}
    return [row for row in mine if row["on_number"] in over]


def _object(raw: Any) -> dict[str, Any]:
    value = json.loads(raw) if isinstance(raw, str) and raw else raw
    return value if isinstance(value, dict) else {}


def _for_any_turn(row: Mapping[str, Any]) -> bool:
    """What the Turn of somebody with less rights than the owner wrote is not told in another's Turn: it comes by itself, with its
    own rights."""
    authority = _object(row["authority_json"])
    return not row["authority_json"] or authority.get("vibe_instance_role") == "owner"


def before(conn: Connection, session_id: str, delivery_ids: Iterable[str], *, message_id: str | None = None) -> list[str]:
    """The Session's own words that stand before an input of the user which they waited for. Only a look: ``take_over`` decides.
    What an accepted message has taken over it has also when it is read again after a restart."""
    rows = [row for row in _answered(conn, session_id, delivery_ids) if _for_any_turn(row)] if message_id is None else conn.execute(sql(
        "SELECT * FROM session_waits WHERE session_id = :sid AND came_with = :message ORDER BY key"), {"sid": session_id, "message": message_id}).mappings().all()
    return [f"[{whose(row['written_at'])}]\n{row['message']}\n" for row in rows]


def take_over(conn: Connection, session_id: str, delivery_ids: Iterable[str], message_id: str) -> None:
    """In the very transaction that accepts these inputs as one message: what waited for them has come, and what the maker was
    told of those who wait for him he has heard."""
    answered = []
    for row in _answered(conn, session_id, delivery_ids):
        if _for_any_turn(row):
            answered.append(row["key"])
            continue
        conn.execute(sql("DELETE FROM session_waits WHERE session_id = :sid AND key = :key"), {"sid": session_id, "key": row["key"]})
        _tell(conn, session_id, {"kind": "answered", "matter": row["address"], "next": _own(row)}, datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
    conn.execute(sql("DELETE FROM session_waits WHERE session_id = :sid AND came_with IS NOT NULL AND came_with <> :message"), {"sid": session_id, "message": message_id})
    conn.execute(sql("UPDATE session_waits SET came_with = :message WHERE session_id = :sid AND key IN (SELECT value FROM json_each(:keys))"),
                 {"message": message_id, "sid": session_id, "keys": json.dumps(answered)})
    for key, count in waiting_for(conn, session_id).items():
        conn.execute(sql("UPDATE session_matters SET told = :count, told_with = :message WHERE session_id = :sid AND key = :key AND told < :count"),
                     {"count": count, "message": message_id, "sid": session_id, "key": key})


def let_go(conn: Connection, message_id: str) -> None:
    """The Session struck its own to-do: it has what it waited for."""
    conn.execute(sql("DELETE FROM session_waits WHERE on_number = (SELECT number FROM agent_messages WHERE room_message_id = :mid AND sender_session_id IS NOT NULL)"),
                 {"mid": message_id})


def moved(conn: Connection, old: int, new: int) -> None:
    """A to-do stands on a new message now, and so does the wait for its answer."""
    conn.execute(sql("UPDATE session_waits SET on_number = :new WHERE on_number = :old"), {"old": old, "new": new})


def whose(written_at: str) -> str:
    """Above what a Session told itself, as it comes back: its own word is nobody's consent, and brings no more rights."""
    return f"Next, written by you {datetime.fromisoformat(written_at).astimezone():%m-%d %H:%M}, not by the user"


def circles(conn: Connection, session_id: str, now: datetime) -> int:
    """Waits that lead back to themselves are taken out, and everybody in the circle is told.

    Only where it is certain: a matter waits for another one if the Session that has it wrote a wait of the SAME name.
    """
    found = 0
    for start in waits(conn, session_id):
        path, at = [], start
        while at is not None and at["on_session"] and (at["session_id"], at["key"]) not in {(row["session_id"], row["key"]) for row in path}:
            path.append(at)
            at = conn.execute(sql("SELECT * FROM session_waits WHERE session_id = :sid AND key = :key"),
                              {"sid": at["on_session"], "key": at["on_key"]}).mappings().first()
        if at is None or (at["session_id"], at["key"]) != (start["session_id"], start["key"]):
            continue
        found += 1
        ring = [f'{row["session_id"]}/{row["name"]}' for row in path]
        for row in path:
            conn.execute(sql("DELETE FROM session_waits WHERE session_id = :sid AND key = :key"), {"sid": row["session_id"], "key": row["key"]})
            _tell(conn, row["session_id"], {"kind": "circle", "of": row["on_session"], "matter": row["address"].partition("/")[2],
                                            "ring": ring, "next": _own(row)}, now.isoformat(timespec="milliseconds"))
    return found


def session_ended(conn: Connection, session_id: str) -> None:
    """A Session is put away: what it had in hand goes with it, whoever waited for it is told, and it waits for nothing itself."""
    for row in conn.execute(sql("DELETE FROM session_waits WHERE on_session = :sid RETURNING *"), {"sid": session_id}).mappings().all():
        if row["session_id"] != session_id:
            _tell(conn, row["session_id"], {"kind": "gone", "of": session_id, "matter": row["address"].partition("/")[2], "next": _own(row)},
                  datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
    for table in ("session_waits", "session_matters", "matter_news"):
        conn.execute(sql(f"DELETE FROM {table} WHERE session_id = :sid"), {"sid": session_id})


#: Matters somebody waits for and whose maker was not asked yet, with how many of his Turns have ended since he last changed the
#: words. Whoever waits is looked up first: that is a handful, however much is in hand.
SOMEBODY_WAITS = (
    "SELECT m.session_id, m.key, m.set_at, (SELECT count(*) FROM (SELECT 1 FROM session_turns t WHERE t.session_id = m.session_id "
    f" AND t.created_at > coalesce((SELECT created_at FROM session_turns WHERE id = m.set_turn), m.set_at) AND t.state = 'terminal' LIMIT {SAME_WORDS})) AS turns, "
    "coalesce((SELECT t.terminal_at FROM session_turns t WHERE t.session_id = m.session_id AND t.state = 'terminal' ORDER BY t.created_at DESC LIMIT 1), m.set_at) AS rests_since "
    "FROM (SELECT DISTINCT on_session, on_key FROM session_waits WHERE on_session IS NOT NULL) w "
    "CROSS JOIN session_matters m ON m.session_id = w.on_session AND m.key = w.on_key WHERE m.ended IS NULL AND m.asked_at IS NULL")


def ask(conn: Connection, session_id: str, key: str, now: datetime) -> bool:
    """Ask the maker once where a matter stands that others wait for."""
    row = conn.execute(sql(
        "UPDATE session_matters SET asked_at = :at WHERE session_id = :sid AND key = :key AND ended IS NULL AND asked_at IS NULL RETURNING *"),
        {"at": now.isoformat(timespec="milliseconds"), "sid": session_id, "key": key}).mappings().first()
    if row is None or not (waiting := waiting_for(conn, session_id).get(key)):
        return False
    _tell(conn, session_id, {"kind": "ask", "matter": row["name"], "line": row["line"], "waiting": waiting}, now.isoformat(timespec="milliseconds"))
    return True
