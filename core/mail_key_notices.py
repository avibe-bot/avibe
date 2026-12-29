"""One message to the person when a friend's mail key changed.

Letters with that friend stop at once, and until now only a line in the contacts
page said so: a partner's letters stayed away without a word to its user. The
debt is written with the stop, in the same transaction, and paid into the
workspace-notifications Session, where failed background work is reported too.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from typing import NamedTuple

from sqlalchemy import func, select

from core import mail
from core.mail import transaction
from core.mail_pins import Binding
from storage.agent_session_rows import reserve_write_lock
from storage.db import retry_sqlite_write
from storage.models import mail_friend_work as work, mail_letters as letters

KIND = "key_notice"
QUESTION = "question_notice"  # A kind of its own: an older version, which has no words for them, passes them over.
#: What rings beside the questions about his other Avibes: an Avibe has written for the first time, a partner proposes somebody for his Contacts.
#: Each has a line for one and a line that counts several.
ASKS = {"first:": "mail.notice.firstLetter", "propose:": "mail.notice.friendProposed"}
FIRST = "first:"
RUNG = "rung"  # That one has rung, and until when it does not again; and of either group when it did.
QUIET = timedelta(hours=1)
ROW = "first_row"  # A first letter that has rung and that he has not seen: a row of its own in his Inbox, one for each ring.
TIMES = 3  # A day, while he takes none of the strangers in: numbers are cheap for somebody who wants to annoy him.
#: In the message, for its push and for the button under it.
EVENT = "contact_request"


class Owed(NamedTuple):
    id: str
    said: dict
    ids: tuple[str, ...] = ()
    group: str | None = None
    asks: str | None = None  # The question it leads to; empty: to all of them. None: it asks nothing.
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
    ask(conn, scope, FIRST, instance, uid, address, now, again=timedelta(days=36500))


def ask(conn, scope, group: str, who: str, uid: str, address: str, now, *, again: timedelta, **more) -> None:
    """Somebody waits for his answer. The same one rings once, however often it asks until ``again``. ``uid`` is the question itself: once it is
    answered, expired or blocked there is nothing to ring for, and nobody has to remember that."""
    from core.mail_friends import _entry, _put

    before = _entry(conn, scope, RUNG, group + who)
    if before and before.due_at > now.isoformat():
        if not _entry(conn, scope, QUESTION, group + who):
            return  # He has been told. Else it still waits for its turn, and is told of the question that stands by then.
    else:
        _put(conn, scope, RUNG, group + who, {}, now, due=now + again)
    said = dict(address=address, text=ASKS[group], uid=uid, **more)
    _put(conn, scope, QUESTION, group + who, said, now, due=now)


def _rang(conn, scope, group: str, now) -> list[str] | None:
    """When it rang today. None: it did, and an older version has written until when it is quiet."""
    from core.mail_friends import _entry

    row = _entry(conn, scope, RUNG, group)
    return json.loads(row.payload_json).get("rang") if row and row.due_at > now.isoformat() else []


def _quiet(conn, scope, group: str, now) -> bool:
    """The first one rings at once. Whoever comes within the hour after it is told of together, in one line: twenty strangers are not twenty rings."""
    rang = _rang(conn, scope, group, now)
    return rang is None or bool(rang) and (rang[-1] > (now - QUIET).isoformat() or group == FIRST and len(rang) >= TIMES)


def _ring(conn, scope, group: str, rang: list[str], now) -> None:
    from core.mail_friends import _put

    tomorrow = (now.astimezone() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    _put(conn, scope, RUNG, group, dict(rang=rang), now, due=max(tomorrow, now + QUIET))


def welcomed(conn, scope, now) -> None:
    """He has taken somebody in, so he does want to hear of them. The hour goes on."""
    if len(rang := _rang(conn, scope, FIRST, now) or []) > 1:
        _ring(conn, scope, FIRST, rang[-1:], now)


def expire(conn, scope, now) -> None:
    conn.execute(work.delete().filter_by(**scope, kind=RUNG).where(work.c.due_at <= now.isoformat()))
    uid = func.json_extract(work.c.payload_json, "$.uid")
    for group in ASKS:
        conn.execute(work.delete().filter_by(**scope, kind=QUESTION).where(work.c.slot.startswith(group), ~_stands(group, uid).exists()))
    conn.execute(work.delete().filter_by(**scope, kind=ROW).where(~_stands(FIRST, uid).exists()))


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
    pairing is asked for: a reset clears the rows with everything else of it."""
    from core import mail_names

    c = letters.c
    found = conn.execute(select(work.c.id, work.c.created_at, c.id.label("letter"), c.from_addr, c.to_bot, c.date, func.substr(c.body, 1, 300).label("text")).join(
        letters, c.id == func.json_extract(work.c.payload_json, "$.uid")).where(work.c.kind == ROW, c.stranger.is_not(None), c.quiet.is_(None)).order_by(work.c.created_at.desc())).all()
    if not found or not mail_names.letters_released(conn) or not mail_names.strangers_released(conn):
        return []
    new = _new_to_him(conn, [row.letter for row in found])
    return [dict(id=row.id, letter=row.letter, address=row.from_addr.removesuffix(mail._SUFFIX), partner=row.to_bot, name=mail_names._bots(conn).get(row.to_bot) or None,
                 at=row.date, rang_at=row.created_at, text=" ".join(row.text.split())[:160]) for row in found if row.letter in new]


def settle(conn, scope, instance) -> None:
    conn.execute(work.delete().filter_by(**scope, kind=KIND, slot=instance))


def owed(engine, binding):
    """At most one a round, so that a ring never waits for more than one message."""
    from core import mail_own

    with engine.connect() as conn:
        at = mail._now()
        scope, asking = asdict(binding), {}
        notices = select(work.c.id, work.c.slot, work.c.payload_json).filter_by(**scope).order_by(work.c.due_at)
        for row in conn.execute(notices.where(work.c.kind == KIND)).all():
            said = json.loads(row.payload_json)
            if text := mail_own.notice(conn, scope, row.slot, said.get("text", "mail.notice.keyChanged")):
                asks = conn.scalar(select(work.c.id).filter_by(**scope, kind=mail_own.ASK, slot=row.slot.removeprefix("own:"))) if text.startswith("mail.notice.ownAsk") else None
                return Owed(row.id, dict(said, text=text), (row.id,), None, asks, binding)
        for row in conn.execute(notices.where(work.c.kind == QUESTION)).all():
            said, group = json.loads(row.payload_json), next((each for each in ASKS if row.slot.startswith(each)), None)
            if group and conn.scalar(_stands(group, said["uid"])) and (group != FIRST or _new_to_him(conn, [said["uid"]])):  # Else he found it himself.
                asking.setdefault(group, []).append((row.id, said))
        for group, found in asking.items():
            if _quiet(conn, scope, group, at):
                continue
            (uid, said), ids = found[0], tuple(uid for uid, _ in found)
            if len(found) == 1:
                return Owed(uid, {key: value for key, value in said.items() if key != "uid"}, ids, group, said["uid"], binding)
            return Owed(uid, dict(text=ASKS[group] + "Many", count=len(found)), ids, group, "", binding)


def _paid(engine, row: Owed) -> bool:
    """Whether it was still owed."""
    from core.mail_friends import _put, changed

    def write():
        with transaction(engine) as conn:
            reserve_write_lock(conn)
            told = conn.execute(work.delete().where(work.c.kind.in_((KIND, QUESTION)), work.c.id.in_(row.ids)).returning(work.c.slot, work.c.payload_json, work.c.created_at)).all()
            if told and row.group:
                now, scope = mail._now(), asdict(row.binding)
                _ring(conn, scope, row.group, [*(_rang(conn, scope, row.group, now) or []), now.isoformat()], now)
                if row.group == FIRST:  # Of several that ring together the newest stands there; all of them lie with the strangers.
                    newest = max(told, key=lambda each: each.created_at)
                    _put(conn, scope, ROW, newest.slot, dict(uid=json.loads(newest.payload_json)["uid"]), now)
                    changed(conn)
            return bool(told)

    return retry_sqlite_write(write)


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


async def deliver(engine, row, translate) -> None:
    """The row's ID names the message: a crash between the two never tells it twice. One that counts several is named by all of them: had somebody
    come in between, he would be struck off with a message that never spoke of him."""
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
        session, text = await asyncio.to_thread(prepare)
        context = MessageContext(user_id="avibe", channel_id=session, platform="avibe",
                                 platform_specific={"agent_session_id": session})
        failures: list = []
        more = {} if row.asks is None else dict(metadata=dict(event=EVENT, contact_request=row.asks))
        name = row.id if len(row.ids) < 2 else hashlib.sha256(" ".join(sorted(row.ids)).encode()).hexdigest()[:32]
        await persist_agent_message_async(context, "notify", text, native_message_id=f"mail-key-changed:{name}", error_sink=failures, **more)
        if not failures:
            await asyncio.to_thread(_paid, engine, row)
    except Exception as exc:
        # Still owed, a later round tries again. Never log the message or the address.
        logging.getLogger(__name__).warning("Mail key notice: %s", type(exc).__name__)
