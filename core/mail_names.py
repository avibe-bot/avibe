"""Local mailbox names. Mutations run under the same SQLite writer as Bot changes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from core import mail_lines
from core.bots import BOT_BACKEND, fallback_handle_base, is_valid_handle, list_bots_in
from storage.agent_session_rows import SYSTEM_BOT_HANDLES, reserve_write_lock
from storage.models import mail_letters, mail_names as names, mail_outbox, state_meta

# What passes for an office of ours or of the mail itself. avibe.bot sends for no such name either (its lib/mail/name.ts), and for every other:
# what the page takes has to be able to write. Both sides are held to tests/fixtures/mail_outgoing.json.
_RESERVED = frozenset({"abuse", "admin", "administrator", "donotreply", "hostmaster", "mailer", "mailerdaemon", "noreply", "postmaster", "root",
                       "security", "webmaster"})
_KEEP = timedelta(days=30)


class Refused(ValueError):
    def __init__(self, code: str, status: int = 409, **details):
        super().__init__(code)
        self.status = status
        self.body = {"error": code, **details}


def reserved(name: str) -> bool:
    """Not to be claimed here, nor believed from a stranger. A name somebody has keeps working."""
    # Hyphens make another name, not another meaning: `no-reply`, `av-ibe-team`.
    bare = name.replace("-", "")
    return bare in _RESERVED or "avibe" in bare


def check_name(name: str) -> None:
    if not isinstance(name, str) or not 2 <= len(name) <= 32:
        raise Refused("name_invalid", 422, rule="length")
    if not re.fullmatch("[a-z0-9-]+", name):
        raise Refused("name_invalid", 422, rule="chars")
    if name.startswith("-") or name.endswith("-"):
        raise Refused("name_invalid", 422, rule="hyphen")


#: Letters between friends, those of Avibes that are no friends, and ordinary mail coming in. They are there for everybody. A row in ``state_meta``
#: with one of these names that says ``false`` stops it on this computer at once, and no page shows it: the way out when something goes wrong.
#: No row, or one that says anything else, stops nothing. For whom avibe.bot carries letters it decides itself, and says so when one is asked for.
LETTERS, STRANGERS, OUTSIDE = "letters.preview", "letters.strangers", "letters.outside"


def _stopped(key: str):
    return select(state_meta.c.key).filter_by(key=key, value_json="false").exists()


def letters_released(conn: Connection) -> bool:
    """Read only. Asked again before every step, so a stop holds from the next one on."""
    return not conn.scalar(select(_stopped(LETTERS)))


def strangers_released(conn: Connection) -> bool:
    """Letters from and to Avibes that are no friends. Only ever together with letters."""
    return letters_released(conn) and not conn.scalar(select(_stopped(STRANGERS)))


def outside_released(conn: Connection) -> bool:
    """Ordinary mail. Only ever together with strangers' letters."""
    return strangers_released(conn) and not conn.scalar(select(_stopped(OUTSIDE)))


def sending_released(conn: Connection, to: str | None = None) -> bool:
    """Ordinary mail out of here, as far as this computer decides. Only ever together with the mail that comes in, which it answers. No row
    stops nothing, as above. A row can also name the only addresses that get one, and what it says otherwise, or cannot be read, stops all.
    Whether avibe.bot sends for this Avibe is its own word: `mail_sending.offered`."""
    if not outside_released(conn):
        return False
    raw = conn.scalar(select(state_meta.c.value_json).filter_by(key="letters.sending"))
    row = _json(raw)
    return raw is None or row is True or isinstance(row, list) and any(isinstance(one, str) and one and (to is None or one.lower() == to.lower()) for one in row)


def _json(raw: str | None):
    try:
        return json.loads(raw or "null")
    except ValueError:
        return None


OUTSIDE_WORD = "letters.outside_word"
SEEN = "letters.seen."  # And after it a thread: up to when its user has seen it.
SENDING_WORD = "letters.sending_word"  # What avibe.bot said last about sending from here.
WAITS = "letters.waits"  # Why avibe.bot cannot be reached for letters, or does not take them, and since when.


def outside_word(conn: Connection) -> str | None:
    """What avibe.bot said last about ordinary mail under this name: open, closed or taken."""
    word = conn.scalar(select(state_meta.c.value_json).filter_by(key=OUTSIDE_WORD))
    return json.loads(word) if word else None


def waits(conn: Connection, *, at_once: bool = False) -> str | None:
    """Why no letter goes or comes for longer than a minute: `allow` this computer the key, `pair_again`, `other_computer`, `no_key` for the
    moment, or `later`: avibe.bot is not reached."""
    from core.mail import _now

    said = _json(conn.scalar(select(state_meta.c.value_json).filter_by(key=WAITS))) or {}
    if at_once:  # For whoever has just pressed: only what was found since.
        return None if said.get("before") else said.get("why")
    return said.get("why") if said.get("since", "~") <= (_now() - timedelta(minutes=1)).isoformat() else None


def waiting(engine) -> tuple[str | None, str | None]:
    """What the exchange has written down last, empty where it has to say it anew; and what the page shows of it."""
    with engine.connect() as conn:
        said = _json(conn.scalar(select(state_meta.c.value_json).filter_by(key=WAITS))) or {}
        return "" if said.get("before") else said.get("why"), waits(conn)


def remember_waits(conn: Connection, why: str | None) -> bool:
    """Since when it does not work stays, whatever the reason is by now. Whether anything has changed."""
    from core.mail import _now

    row = conn.execute(select(state_meta.c.value_json).filter_by(key=WAITS)).first()
    if not why:
        return bool(conn.execute(state_meta.delete().filter_by(key=WAITS)).rowcount)
    said, now = _json(row.value_json) if row else None, _now().isoformat()
    if said and said.get("why") == why and not said.get("before"):
        return False
    values = dict(value_json=json.dumps(dict(why=why, since=(said or {}).get("since", now))), updated_at=now)
    conn.execute(insert(state_meta).values(key=WAITS, **values).on_conflict_do_update(index_elements=["key"], set_=values))
    return True


def address_suffix(conn: Connection) -> str:
    """What makes an address of here one for everybody. Without it only another Avibe finds the way, and where ordinary mail does not come in
    nobody else shall try. Until avibe.bot has spoken it comes in, as on the page."""
    from core.mail import _SUFFIX

    return _SUFFIX if outside_released(conn) and outside_word(conn) in (None, "open") else ""


def remember_outside(conn: Connection, word: str) -> None:
    values = dict(value_json=json.dumps(word), updated_at=datetime.now(timezone.utc).isoformat())
    conn.execute(insert(state_meta).values(key=OUTSIDE_WORD, **values).on_conflict_do_update(index_elements=["key"], set_=values))


def advertises_mail(conn: Connection, bot: str) -> bool:
    own = select(names.c.name).filter_by(bot=bot, closed_at=None, writes_from=True).exists()
    return bool(conn.scalar(select(~_stopped(LETTERS) & own)))


def has_open_mailbox() -> bool:
    """Best-effort disclosure before reset, also while letters are stopped. Never bootstrap or wait for SQLite."""
    try:
        import sqlite3
        from contextlib import closing
        from config.paths import get_sqlite_state_path

        path = get_sqlite_state_path()
        if not path.is_file():
            return False
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            if db.execute("SELECT 1 FROM mail_names WHERE closed_at IS NULL LIMIT 1").fetchone():
                return True
            return db.execute("SELECT 1 FROM mail_friends LIMIT 1").fetchone() is not None
    except Exception:
        return False


def open_generation(conn: Connection) -> str | None:
    """One covering index seek. Even an immediate close/reopen changes the fence."""
    return conn.scalar(select(names.c.generation).filter_by(closed_at=None).limit(1))


def writer(conn: Connection, bot: str) -> str | None:
    return conn.scalar(select(names.c.name).filter_by(bot=bot, closed_at=None, writes_from=True).limit(1))


def sends_as(conn: Connection, bot: str, wanted: str, label: str) -> str:
    """The name that a partner wants to write from this once: one of its own that are open. Its default is what `writer` says."""
    from core.mail import _SUFFIX, MailError

    name, at, host = wanted.strip().lower().partition("@")
    own = conn.scalars(select(names.c.name).filter_by(bot=bot, closed_at=None, removed=False).order_by(names.c.writes_from.desc(), names.c.name)).all()
    if name not in own or at and host.removesuffix(_SUFFIX) != label:
        raise MailError("not_your_address", names=own)
    return name


def recipient(conn: Connection, name: str) -> str | None:
    return conn.scalar(select(names.c.bot).filter_by(name=name, closed_at=None))


def _until(closed: str) -> str:
    return (datetime.fromisoformat(closed) + _KEEP).isoformat()


def _bots(conn: Connection) -> dict[str, str]:
    return {bot.handle: bot.display_name for bot in list_bots_in(conn)
            if bot.handle not in SYSTEM_BOT_HANDLES and bot.agent.enabled and bot.agent.backend == BOT_BACKEND}


def called(conn: Connection, bot: str, main: str) -> str:
    """How a partner is called wherever its user sees it. The main one may have no name of its own: then it is the page's word for it, `main`."""
    return (_bots(conn).get(bot) or "").strip() or (main if bot == "main" else bot)


def mailbox(conn: Connection, bot: str) -> dict:
    rows = conn.execute(select(names).filter_by(bot=bot).order_by(names.c.since, names.c.name)).all()
    return {"bot": bot, "open": any(not row.closed_at for row in rows), "names": [
        dict(name=row.name, note=row.note, writes_from=row.writes_from, since=row.since,
             returns=not row.removed, closed_at=row.closed_at, back_until=_until(row.closed_at) if row.closed_at else None)
        for row in rows
    ]}


def list_mailboxes(conn: Connection, origin: str, instance_id: str) -> list[dict]:
    """One count across writers, excluding old pairings, local retries and settled mail."""
    from core.mail import _now

    box, letters = mail_outbox.c, mail_letters.c
    counts = select(letters.from_bot, func.count()).select_from(mail_outbox).join(
        mail_letters, letters.id == box.row_id).where(
            box.backend_origin == origin, box.local_instance_id == instance_id, box.state == "accepted",
            box.accepted_at > (_now() - timedelta(days=14)).isoformat(),
        ).group_by(letters.from_bot)
    sent = dict(conn.execute(counts).all())
    bots = [dict(mailbox(conn, bot), sent_open=sent.get(bot, 0)) for bot in _bots(conn)]
    recipients = [bot["bot"] for bot in bots if bot["names"]]
    if recipients:
        c = mail_letters.c
        # Labels can change. Keep the recipient Bot as well as the name so a
        # later claimant cannot inherit the first Bot's correspondence count.
        name = func.substr(c.to_addr, 1, func.instr(c.to_addr, "@") - 1)
        usage = select(c.to_bot, name, func.count(c.peer_instance_id.distinct())).where(
            c.to_bot.in_(recipients), c.route == "incoming").group_by(c.to_bot, name)
        counts = {(bot, key): n for bot, key, n in conn.execute(usage)}
        for bot in bots:
            for entry in bot["names"]:
                entry["used"] = counts.get((bot["bot"], entry["name"]), 0)
    return bots


def suggest(conn: Connection, bot: str) -> str:
    """The name everybody here calls it by. Only where a mailbox may not bear that one, as `main`, the sounds of its display name."""
    display = _bots(conn).get(bot)
    if display is None:
        raise Refused("changed")
    sounds = fallback_handle_base(display)[:32].rstrip("-")
    base = next((name for name in (bot, sounds) if len(name) >= 2 and name != "main" and not reserved(name)), "mail")
    taken = set(conn.scalars(select(names.c.name)))
    candidate = base
    number = 1
    while candidate in taken:
        number += 1
        suffix = f"-{number}"
        candidate = base[:32-len(suffix)].rstrip("-") + suffix
    return candidate


def _withdraw(conn: Connection, bot: str, name: str | None = None) -> None:
    from core.mail import NOT_GONE, outbox_end

    c = mail_outbox.c
    source = select(mail_letters.c.id).correlate(mail_outbox).where(
        mail_letters.c.id == c.row_id, mail_letters.c.route == "outgoing", mail_letters.c.from_bot == bot)
    if name is not None:
        source = source.where(mail_letters.c.from_addr.startswith(name + "@"))
    outbox_end(conn, c.state.in_(NOT_GONE) & source.exists(), "withdrawn")


def close_mailbox(conn: Connection, bot: str | None, now: datetime, *, removed=False) -> bool:
    # Individually removed names must not come back on a whole-mailbox reopen.
    active = names.update().filter_by(closed_at=None)
    if bot is not None:  # Pairing reset closes all mailboxes in one transaction.
        active = active.filter_by(bot=bot)
    changed = bool(conn.execute(active.values(closed_at=now.isoformat())).rowcount)
    untold = bot is not None and (opening(conn, bot) or {}).get("was") is not None
    conn.execute(state_meta.delete().where(state_meta.c.key.startswith(OPENING, autoescape=True) if bot is None else state_meta.c.key == OPENING + bot))
    if changed and bot is not None:  # Reset ends all outstanding letters as pairing_reset itself.
        _withdraw(conn, bot)
        if not removed and not untold:  # Of the end of a mailbox that it never heard of nobody is told.
            mail_lines.mailbox(conn, bot, mail_lines.CLOSED)
    if removed and bot is not None:
        mail_lines.clear(conn, bot)
    return changed


def _claim(conn: Connection, bot: str, name: str, note: str | None, writes_from: bool, now: datetime) -> str:
    check_name(name)
    if reserved(name):
        raise Refused("name_reserved", 422)
    found = conn.execute(select(names).filter_by(name=name)).first()
    if found:
        if not found.closed_at:
            raise Refused("name_taken", bot=found.bot)
        if found.bot != bot:
            until = _until(found.closed_at)
            if now < datetime.fromisoformat(until):
                raise Refused("name_kept", bot=found.bot, until=until)
        elif note is None:
            note = found.note
    values = dict(bot=bot, note=note or "", writes_from=writes_from, since=now.isoformat(), closed_at=None,
                  removed=False, generation=uuid4().hex)
    if found:
        conn.execute(names.update().filter_by(name=name).values(**values))
    else:
        conn.execute(names.insert().values(name=name, **values))
    return values["note"]


def open_anew(conn: Connection, bot: str) -> dict | None:
    """It is open here and avibe.bot does not know it: `begin_opening` goes on with it. None: this partner has none open."""
    reserve_write_lock(conn)
    return mailbox(conn, bot) if isinstance(bot, str) and writer(conn, bot) else None


OPENING = "letters.opening."  # And after it a partner: its mailbox is open here, and avibe.bot does not know that yet.


def opening(conn: Connection, bot: str) -> dict | None:
    return _json(conn.scalar(select(state_meta.c.value_json).filter_by(key=OPENING + bot)))


def names_before(conn: Connection, bot: str, name: str | None) -> list[dict]:
    """Of this partner, and the one it is about to take from another whose time for it is over: for `take_back`."""
    return [dict(row) for row in conn.execute(select(names).where((names.c.bot == bot) | (names.c.name == name))).mappings()]


def begin_opening(conn: Connection, bot: str, was: list[dict] | None, address: str, *, taken: str | None = None) -> str:
    """Written down with the opening itself, so that whoever sees the registration first says it to the partner, once, also when the one who
    pressed is gone by then. ``was``: the names before. None: an earlier version has left it half open, and has told the partner of it.
    ``taken``: the name that it has taken with this very opening, from another partner perhaps."""
    from core.mail import _now

    token = uuid4().hex
    values = dict(value_json=json.dumps(dict(token=token, was=was, address=address, taken=taken)), updated_at=_now().isoformat())
    conn.execute(insert(state_meta).values(key=OPENING + bot, **values).on_conflict_do_update(index_elements=["key"], set_=values))
    # The exchange tries at once where it sees another generation, and it looks at one name of all that are open.
    conn.execute(names.update().filter_by(closed_at=None).values(generation=uuid4().hex))
    # What stood in the way before is asked anew. Since when stays, for others may have a mailbox that worked, and their cards say it.
    if said := _json(conn.scalar(select(state_meta.c.value_json).filter_by(key=WAITS))):
        conn.execute(state_meta.update().filter_by(key=WAITS).values(value_json=json.dumps(dict(said, before=token))))
    return token


def _end_opening(conn: Connection, bot: str) -> None:
    conn.execute(state_meta.delete().filter_by(key=OPENING + bot))


def opened(conn: Connection, bot: str) -> None:
    """avibe.bot knows it. Now the partner has a mailbox, and hears of it."""
    said = opening(conn, bot)
    _end_opening(conn, bot)
    if said and said["was"] is not None and (name := writer(conn, bot)):
        mail_lines.mailbox(conn, bot, mail_lines.OPENED, f"{name}@{said['address']}")


def all_opened(conn: Connection) -> bool:
    """For the exchange, after a round in which avibe.bot had its key. Whether there was any."""
    bots = [key.removeprefix(OPENING) for key in conn.scalars(_openings())]
    for bot in bots:
        opened(conn, bot)
    return bool(bots)


def _openings():
    return select(state_meta.c.key).where(state_meta.c.key.startswith(OPENING, autoescape=True))


def any_opening(engine) -> bool:
    with engine.connect() as conn:
        return conn.scalar(_openings().limit(1)) is not None


def not_opened(conn: Connection, bot: str) -> None:
    """The opening never was: nobody reached that address, and nobody has been told of it. What an earlier version had told is taken back aloud."""
    begun = opening(conn, bot)
    was = begun["was"]
    if was is None:
        _end_opening(conn, bot)
        close_mailbox(conn, bot, datetime.now(timezone.utc))
        return
    _withdraw(conn, bot)  # What the partner wrote in these seconds.
    conn.execute(names.delete().where((names.c.bot == bot) | (names.c.name == begun.get("taken"))))
    there = set(conn.scalars(select(names.c.name)))  # An old one of his that somebody else has taken in these seconds stays theirs.
    if back := [row for row in was if row["name"] not in there]:
        conn.execute(names.insert(), back)
    _end_opening(conn, bot)


def edit(conn: Connection, action: str, data: dict, *, label: str = "local", told: bool = True) -> dict:
    """Caller owns the transaction. A refused rename rolls back both halves. ``told``: the partner hears of an opening at once; else it does when
    avibe.bot knows of it, and the caller has begun that (`begin_opening`)."""
    fields = {"open": {"bot", "name", "note"}, "add": {"bot", "name", "note", "writes_from"},
              "change": {"bot", "name", "new_name", "note", "writes_from"}, "close": {"bot", "name"}}
    if action not in fields or not isinstance(data, dict) or data.keys() - fields[action]:
        raise Refused("invalid_request", 422)
    bot, name, note = data.get("bot"), data.get("name"), data.get("note")
    if (not is_valid_handle(bot) or any(not isinstance(data[k], str) for k in data.keys() - {"writes_from"})
            or type(data.get("writes_from", False)) is not bool or action in ("add", "change") and name is None
            or note is not None and (len(note) > 512 or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", note))):
        raise Refused("invalid_request", 422)
    if name is not None:
        check_name(name)
    reserve_write_lock(conn)
    if bot not in _bots(conn):
        raise Refused("changed")
    now = datetime.now(timezone.utc)
    active = names.update().filter_by(bot=bot, closed_at=None)
    current = writer(conn, bot)
    if action == "open":
        if current:
            raise Refused("changed")
        # Reclaiming the last writer can leave only secondary names. Choose
        # the oldest remaining one, never a name now owned by another Bot.
        prior = conn.scalar(select(names.c.name).filter_by(bot=bot, removed=False).order_by(
            names.c.writes_from.desc(), names.c.since, names.c.name).limit(1))
        if prior:
            if (name is not None and name != prior) or note is not None:
                raise Refused("changed")
            conn.execute(names.update().filter_by(bot=bot, removed=False).values(
                closed_at=None, writes_from=names.c.name == prior, generation=uuid4().hex))
        elif name is None:
            raise Refused("changed")
        else:
            _claim(conn, bot, name, note, True, now)
        if told:
            mail_lines.mailbox(conn, bot, mail_lines.OPENED, f"{writer(conn, bot)}@{label}")
    elif not current:
        raise Refused("changed")
    elif action == "add":
        primary = data.get("writes_from", False)
        note = _claim(conn, bot, name, note, primary, now)
        mail_lines.mailbox(conn, bot, mail_lines.ADDED, f"{name}@{label}", note)
        if primary:
            conn.execute(active.where(names.c.name == current).values(writes_from=False))
    elif action == "close" and name is None:
        close_mailbox(conn, bot, now)
    else:
        row = conn.execute(select(names).filter_by(name=name, bot=bot, closed_at=None)).first()
        if row is None:
            raise Refused("changed")
        if row.writes_from and (action == "close" or data.get("writes_from") is False):
            another = conn.scalar(select(names.c.name).filter_by(bot=bot, closed_at=None, writes_from=False).limit(1))
            raise Refused("writes_from" if another else "last_name")
        if action == "change":
            primary = data.get("writes_from", row.writes_from)
            if primary and not row.writes_from:
                conn.execute(active.where(names.c.name == current).values(writes_from=False))
            note = data.get("note", row.note)
            if "new_name" not in data:
                conn.execute(active.where(names.c.name == name).values(note=note, writes_from=primary))
                if note != row.note:
                    mail_lines.mailbox(conn, bot, mail_lines.ADDED, f"{name}@{label}", note, refresh=True)
                return mailbox(conn, bot)
            new_name = data["new_name"]
            _claim(conn, bot, new_name, note, primary, now)
            mail_lines.mailbox(conn, bot, mail_lines.ADDED, f"{new_name}@{label}", note)
        conn.execute(active.where(names.c.name == name).values(closed_at=now.isoformat(), removed=True, writes_from=False))
        _withdraw(conn, bot, name)
        mail_lines.mailbox(conn, bot, mail_lines.REMOVED, f"{name}@{label}")
    return mailbox(conn, bot)
