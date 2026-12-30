"""What the person hears of about his mail, once each, and where.

- A contact's key changed, or a question about his other Avibes: a message in the workspace-notifications Session, where failed work is reported too.
- Somebody nobody here knows has written for the first time: a row of its own in his Inbox, and a ring.
- A partner proposes somebody for his Contacts: a card in that partner's chat.

Each debt is written with its reason, in the same transaction. A later round of the exchange pays it.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import logging
from typing import NamedTuple

from sqlalchemy import func, select

from core import mail, mail_enclosed
from core.mail import transaction
from core.mail_pins import Binding
from storage.agent_session_rows import reserve_write_lock
from storage.db import retry_sqlite_write
from storage.models import mail_friend_work as work, mail_letters as letters

KIND = "key_notice"
QUESTION = "question_notice"  # A kind of its own: an older version, which has no words for them, passes them over.
FIRST, PROPOSED = "first:", "propose:"  # The beginnings of its slots.
RUNG = "rung"  # That this Avibe has rung, for good; and under FIRST alone when any of them did.
QUIET = timedelta(hours=1)
AGAIN = timedelta(minutes=5)  # After a card that could not be written.
#: A first letter that has rung and that he has not seen: a row of its own in his Inbox, one for each ring. They lie apart from all that is kept of a pairing, which
#: only grows, for every page asks for them at each turn.
ROWS = dict(backend_origin="", local_instance_id="", kind="first_row")
TIMES = 3  # A day, while he takes none of the strangers in: numbers are cheap for somebody who wants to annoy him.
#: In the message, for its push and for the button under it.
EVENT = "contact_request"


class Owed(NamedTuple):
    id: str
    said: dict
    ids: tuple[str, ...] = ()
    group: str | None = None
    asks: str | None = None  # The question or the letter it leads to; empty: to all of them. None: it asks nothing.
    binding: Binding | None = None


def owe(conn, scope, friend, now) -> None:
    from core.mail_friends import _put

    # A friend that is blocked is silent already; its owner asked for that.
    if not friend.blocked_at:
        address = f"{friend.name}@{friend.label}" if friend.name else friend.label
        own = dict(text="mail.notice.ownKey") if friend.added_by == "@own" else {}
        _put(conn, scope, KIND, friend.instance_id, dict(address=address, **own), now, due=now)


def tell(conn, scope, slot, text, address, now, **more) -> None:
    """Something else about an Avibe that he is to hear once, in the same place."""
    from core.mail_friends import _put

    _put(conn, scope, KIND, slot, dict(address=address, text=text, **more), now, due=now)


def first(conn, scope, instance: str, uid: str, address: str, now) -> None:
    """The first letter of an Avibe that nobody here knows. By its number and once for good, under whatever name it writes. ``uid``: that letter. Taken
    into Contacts, blocked or gone before its turn, there is nothing to ring for. Where somebody of it stands there, or a letter of it lies here from
    before, it is not the first."""
    from core.mail_friends import _ACTIVE, _entry, _friend, _put

    friend, c = _friend(conn, scope, instance), letters.c
    if friend and friend.state in _ACTIVE:
        return
    # One that went to a name nobody has here, or to Junk, he has not been told of either.
    if not _entry(conn, scope, RUNG, FIRST + instance) and conn.scalar(select(c.id).filter_by(peer_instance_id=instance, route="incoming", quiet=None).where(c.id != uid).limit(1)):
        _put(conn, scope, RUNG, FIRST + instance, {}, now, due=now + timedelta(days=36500))
        return
    before, waits = _entry(conn, scope, RUNG, FIRST + instance), _entry(conn, scope, QUESTION, FIRST + instance)
    if waits and not _new_to_him(conn, [json.loads(waits.payload_json)["uid"]]):  # He found that one himself before its turn, so this one is not the first.
        conn.execute(work.delete().filter_by(**scope, kind=QUESTION, slot=FIRST + instance))
        waits = None
    if before and not waits:
        return  # He has been told, or knows. Else it still waits for its turn, and is told of the letter that stands by then.
    if not before:
        _put(conn, scope, RUNG, FIRST + instance, {}, now, due=now + timedelta(days=36500))
    _put(conn, scope, QUESTION, FIRST + instance, dict(address=address, text="mail.notice.firstLetter", uid=uid), now, due=now)


def proposed(conn, scope, label: str, uid: str, bot: str, address: str, topic: str | None, now) -> None:
    """``uid``: the proposal itself. Answered, taken back or expired before its turn there is nothing to ask, and nobody has to remember that. The words are
    for an older version on the same data, which tells it among the notices."""
    from core import mail_names
    from core.mail_friends import _put

    name = mail_names._bots(conn).get(bot) or (None if bot == "main" else bot)
    _put(conn, scope, QUESTION, PROPOSED + label, dict(uid=uid, bot=bot, topic=topic, address=address, name=name, text="mail.notice.friendProposed"), now, due=now)


def _rang(conn, scope, now) -> list[str]:
    """When strangers rang today."""
    from core.mail_friends import _entry

    row = _entry(conn, scope, RUNG, FIRST)
    return json.loads(row.payload_json).get("rang", []) if row and row.due_at > now.isoformat() else []


def _quiet(conn, scope, now) -> bool:
    """The first one rings at once. Whoever comes within the hour after it is told of together, in one line: twenty strangers are not twenty rings."""
    rang = _rang(conn, scope, now)
    return bool(rang) and (rang[-1] > (now - QUIET).isoformat() or len(rang) >= TIMES)


def _ring(conn, scope, rang: list[str], now) -> None:
    from core.mail_friends import _put

    tomorrow = (now.astimezone() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    _put(conn, scope, RUNG, FIRST, dict(rang=rang), now, due=max(tomorrow, now + QUIET))


def welcomed(conn, scope, now) -> None:
    """He has taken somebody in, so he does want to hear of them. The hour goes on."""
    if len(rang := _rang(conn, scope, now)) > 1:
        _ring(conn, scope, rang[-1:], now)


def expire(conn, scope, now) -> None:
    conn.execute(work.delete().filter_by(**scope, kind=RUNG).where(work.c.due_at <= now.isoformat()))
    uid = func.json_extract(work.c.payload_json, "$.uid")
    for group in (FIRST, PROPOSED):
        conn.execute(work.delete().filter_by(**scope, kind=QUESTION).where(work.c.slot.startswith(group), ~_stands(group, uid).exists()))
    conn.execute(work.delete().filter_by(**ROWS).where(~_stands(FIRST, uid).exists()))


def _stands(group: str, uid):
    """What it rings for, as long as it does: the question that waits, or the letter while its writer is a stranger."""
    question = work.alias("question").c
    if group == FIRST:
        return select(letters.c.id).where(letters.c.id == uid, letters.c.stranger.is_not(None), letters.c.quiet.is_(None))
    return select(question.id).where(question.id == uid, question.due_at > mail._now().isoformat())


def _new_to_him(conn, uids) -> set[str]:
    """Of these letters the ones that he has not seen, by what 「邮件」 says: whatever he does there or in the Inbox is one and the same."""
    from core import mail_pages

    c = letters.c
    found = conn.execute(select(c.id, c.date, mail_pages._key(c).label("key")).where(c.id.in_(uids))).all() if uids else []
    seen = mail_pages._seen(conn, {row.key for row in found})
    return {row.id for row in found if (row.date, row.id) > seen[row.key]}


def rows(conn) -> list[dict]:
    """The first letters that stand in his Inbox, newest first. Only for the owner, and only while the letter is a stranger's that he has not seen. No
    pairing is asked for: a reset clears the rows with everything else of it. Every page asks this at each turn, so it looks at them alone."""
    from core import mail_list, mail_names

    c = letters.c
    found = conn.execute(select(work.c.id, work.c.created_at, c.id.label("letter"), c.from_addr, c.to_bot, c.date, c.enclosed, func.substr(c.body, 1, 300).label("text")).join(
        letters, c.id == func.json_extract(work.c.payload_json, "$.uid")).filter(
        *(work.c[key] == value for key, value in ROWS.items()), c.stranger.is_not(None), c.quiet.is_(None)).order_by(work.c.created_at.desc())).all()
    if not found or not mail_names.letters_released(conn) or not mail_names.strangers_released(conn):
        return []
    new = _new_to_him(conn, [row.letter for row in found])
    return [dict(id=row.id, letter=row.letter, address=row.from_addr.removesuffix(mail._SUFFIX), partner=row.to_bot, name=mail_names._bots(conn).get(row.to_bot) or None,
                 at=row.date, rang_at=row.created_at, text=" ".join(mail_list._spoken(mail_enclosed.beginning("incoming", row.text, row.enclosed)).split())[:160]) for row in found if row.letter in new]


def settle(conn, scope, instance) -> None:
    conn.execute(work.delete().filter_by(**scope, kind=KIND, slot=instance))


def owed(engine, binding):
    """At most one a round, so that a ring never waits for more than one message."""
    from core import mail_own

    with engine.connect() as conn:
        scope, letters_ = asdict(binding), []
        notices = select(work.c.id, work.c.slot, work.c.payload_json).filter_by(**scope).order_by(work.c.due_at)
        for row in conn.execute(notices.where(work.c.kind == KIND)).all():
            said = json.loads(row.payload_json)
            if text := mail_own.notice(conn, scope, row.slot, said.get("text", "mail.notice.keyChanged")):
                asks = conn.scalar(select(work.c.id).filter_by(**scope, kind=mail_own.ASK, slot=row.slot.removeprefix("own:"))) if text.startswith("mail.notice.ownAsk") else None
                return Owed(row.id, dict(said, text=text), (row.id,), None, asks, binding)
        for row in conn.execute(notices.where(work.c.kind == QUESTION, work.c.due_at <= mail._now().isoformat())).all():
            said, group = json.loads(row.payload_json), next((each for each in (FIRST, PROPOSED) if row.slot.startswith(each)), None)
            if not group or not conn.scalar(_stands(group, said["uid"])):
                continue
            if group == PROPOSED:
                return Owed(row.id, said, (row.id,), group, said["uid"], binding)
            if _new_to_him(conn, [said["uid"]]):  # Else he found it himself.
                letters_.append((row.id, said))
        if not letters_ or _quiet(conn, scope, mail._now()):
            return None
        (uid, said), ids = letters_[0], tuple(uid for uid, _ in letters_)
        if len(letters_) == 1:
            return Owed(uid, {key: value for key, value in said.items() if key != "uid"}, ids, FIRST, said["uid"], binding)
        return Owed(uid, dict(text="mail.notice.firstLetterMany", count=len(letters_)), ids, FIRST, "", binding)


def _paid(engine, row: Owed) -> bool:
    """Whether it was still owed."""
    from core.mail_friends import _put, changed

    def write():
        with transaction(engine) as conn:
            reserve_write_lock(conn)
            told = conn.execute(work.delete().where(work.c.kind.in_((KIND, QUESTION)), work.c.id.in_(row.ids)).returning(work.c.slot, work.c.payload_json, work.c.created_at)).all()
            if told and row.group == FIRST:  # Of several that ring together the newest stands there; all of them lie with the strangers.
                now, scope, newest = mail._now(), asdict(row.binding), max(told, key=lambda each: each.created_at)
                _ring(conn, scope, [*_rang(conn, scope, now), now.isoformat()], now)
                _put(conn, {key: ROWS[key] for key in scope}, ROWS["kind"], newest.slot, dict(uid=json.loads(newest.payload_json)["uid"]), now)
                changed(conn)
            return bool(told)

    return retry_sqlite_write(write)


def _later(engine, row: Owed) -> None:
    """Its card could not be written: the next ones do not wait behind it."""
    def write():
        with transaction(engine) as conn:
            reserve_write_lock(conn)
            conn.execute(work.update().filter_by(kind=QUESTION, id=row.id).values(due_at=(mail._now() + AGAIN).isoformat()))

    retry_sqlite_write(write)


def _ring_first(engine, row: Owed, translate) -> None:
    """A stranger's first letter is no message of ours: it has its row in the Inbox, written in one step with the end of the debt, and then rings. Cut
    in between it stands there and has not rung, which is better than twice."""
    from core.web_push_notifications import push_first_letter

    if not _paid(engine, row):
        return
    with engine.connect() as conn:
        found = next((each for each in rows(conn) if each["letter"] == row.asks), None) if row.asks else None
    said = dict(row.said)
    if found:
        said = dict(text="mail.notice.firstLetterTo", address=found["address"], name=found["name"] or translate("error.bots.mainBotDefaultName"))
    push_first_letter(translate(said.pop("text"), **said), row.asks or None, lambda: _waits(engine, row.asks))


def _waits(engine, letter) -> bool:
    """It has not been seen meanwhile. One that counts several waits as long as any row stands."""
    with engine.connect() as conn:
        return any(letter in (None, "", each["letter"]) for each in rows(conn))


def _proposer(engine, uid) -> str:
    """Who proposed it: a debt that an earlier version has left does not say."""
    with engine.connect() as conn:
        return json.loads(conn.scalar(select(work.c.payload_json).filter_by(kind="proposal", id=uid)) or "{}").get("bot") or "main"


async def deliver(engine, row, translate) -> None:
    """What it is about names the message: a crash between the two never tells it twice."""
    from core import mail_send_cards
    from core.message_mirror import persist_agent_message_async
    from core.storage_notices import _workspace_session
    from modules.im.base import MessageContext

    def prepare():
        said = dict(row.said)
        if "until" in said:  # In the time of this computer, which is his.
            until, today = (datetime.fromisoformat(said.pop("until")) + timedelta(seconds=59)).astimezone(), mail._now().astimezone().date()
            said["time"] = until.strftime("%H:%M" if until.date() == today else "%m-%d %H:%M")
        if "name" in said and not said["name"]:  # The main partner, as long as nobody has given it a name.
            said["name"] = translate("error.bots.mainBotDefaultName")
        return _workspace_session(translate("harness.notice.workspaceSession")), translate(said.pop("text"), **said)

    try:
        if row.group == FIRST:
            return await asyncio.to_thread(_ring_first, engine, row, translate)
        if row.group == PROPOSED:
            said, written = row.said, False
            try:
                written = await mail_send_cards.propose(engine, row.asks, said.get("bot") or await asyncio.to_thread(_proposer, engine, row.asks), said["address"], said.get("topic"), translate)
            finally:
                await asyncio.to_thread(_paid if written else _later, engine, row)
            return
        session, text = await asyncio.to_thread(prepare)
        context = MessageContext(user_id="avibe", channel_id=session, platform="avibe",
                                 platform_specific={"agent_session_id": session})
        failures: list = []
        more = {} if row.asks is None else dict(metadata=dict(event=EVENT, contact_request=row.asks))
        await persist_agent_message_async(context, "notify", text, native_message_id=f"mail-key-changed:{row.id}", error_sink=failures, **more)
        if not failures:
            await asyncio.to_thread(_paid, engine, row)
    except Exception as exc:
        # Still owed, a later round tries again. Never log the message or the address.
        logging.getLogger(__name__).warning("Mail key notice: %s", type(exc).__name__)
