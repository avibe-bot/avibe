"""One message to the person when a friend's mail key changed.

Letters with that friend stop at once, and until now only a line in the contacts
page said so: a partner's letters stayed away without a word to its user. The
debt is written with the stop, in the same transaction, and paid into the
workspace-notifications Session, where failed background work is reported too.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta
import hashlib
import json
import logging
import re
from typing import NamedTuple

from sqlalchemy import func, select

from core import mail
from core.mail import transaction
from core.mail_pins import Binding
from storage.agent_session_rows import reserve_write_lock
from storage.db import retry_sqlite_write
from storage.models import mail_friend_work as work

KIND = "key_notice"
QUESTION = "question_notice"  # A kind of its own: an older version, which has no words for them, passes them over.
#: What rings beside the questions about his other Avibes: an Avibe has written for the first time, a partner proposes somebody for his Contacts.
#: Each has a line for one and a line that counts several.
ASKS = {"first:": "mail.notice.firstLetter", "propose:": "mail.notice.friendProposed"}
FIRST = "first:"
RUNG = "rung"  # That one has rung, and until when it does not again; and of either group since when it is quiet for an hour.
QUIET = timedelta(hours=1)
#: What nobody sees, what turns the line round, and every quotation mark, as on the page (`friendsModel.ts`).
_UNSEEN = re.compile("[\u061c\u115f\u1160\u180e\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\u2800\u3164\ufeff\uffa0\"“”„「」『』｢｣]")
#: In the message, for its push and for the button under it.
EVENT = "contact_request"
LETTER = "first_letter"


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
    into Contacts, blocked or gone before its turn, there is nothing to ring for."""
    ask(conn, scope, FIRST, instance, uid, address, now, again=timedelta(days=36500))


def ask(conn, scope, group: str, who: str, uid: str, address: str, now, *, note: str = "", again: timedelta, **more) -> None:
    """Somebody waits for his answer. The same one rings once, however often it asks until ``again``. ``uid`` is the question itself: once it is
    answered, expired or blocked there is nothing to ring for, and nobody has to remember that."""
    from core.mail_friends import _entry, _put
    from core.mail_send_cards import _inert

    before = _entry(conn, scope, RUNG, group + who)
    if before and before.due_at > now.isoformat():
        if not _entry(conn, scope, QUESTION, group + who):
            return  # He has been told. Else it still waits for its turn, and is told of the question that stands by then.
    else:
        _put(conn, scope, RUNG, group + who, {}, now, due=now + again)
    # A stranger's words in a line of ours. They must not close our quotes and go on as if we were speaking, name a file that this computer would
    # look for, or somebody here.
    note = _inert(_UNSEEN.sub("", note)).strip()
    said = dict(address=address, text=ASKS[group] + ("Note" if note else ""), uid=uid, **(dict(note=note) if note else {}), **more)
    _put(conn, scope, QUESTION, group + who, said, now, due=now)


def expire(conn, scope, now) -> None:
    conn.execute(work.delete().filter_by(**scope, kind=RUNG).where(work.c.due_at <= now.isoformat()))
    question = work.alias("question").c
    for group in ASKS:
        conn.execute(work.delete().filter_by(**scope, kind=QUESTION).where(
            work.c.slot.startswith(group), ~select(question.id).where(question.id == func.json_extract(work.c.payload_json, "$.uid")).exists()))


def settle(conn, scope, instance) -> None:
    conn.execute(work.delete().filter_by(**scope, kind=KIND, slot=instance))


def owed(engine, binding):
    """At most one a round, so that a ring never waits for more than one message."""
    from core import mail_own

    with engine.connect() as conn:
        scope, now, asking = asdict(binding), mail._now().isoformat(), {}
        notices = select(work.c.id, work.c.slot, work.c.payload_json).filter_by(**scope).order_by(work.c.due_at)
        for row in conn.execute(notices.where(work.c.kind == KIND)).all():
            said = json.loads(row.payload_json)
            if text := mail_own.notice(conn, scope, row.slot, said.get("text", "mail.notice.keyChanged")):
                asks = conn.scalar(select(work.c.id).filter_by(**scope, kind=mail_own.ASK, slot=row.slot.removeprefix("own:"))) if text.startswith("mail.notice.ownAsk") else None
                return Owed(row.id, dict(said, text=text), (row.id,), None, asks, binding)
        for row in conn.execute(notices.where(work.c.kind == QUESTION)).all():
            said, group = json.loads(row.payload_json), next((each for each in ASKS if row.slot.startswith(each)), None)
            if group and conn.scalar(select(work.c.id).filter_by(**scope, id=said["uid"]).where(work.c.due_at > now)):
                asking.setdefault(group, []).append((row.id, said))
        # The first one rings at once. Whoever comes within the hour after it is told of together, in one line: twenty strangers are not twenty rings.
        for group, found in asking.items():
            quiet = conn.scalar(select(work.c.due_at).filter_by(**scope, kind=RUNG, slot=group))
            if quiet and quiet > now:
                continue
            (uid, said), ids = found[0], tuple(uid for uid, _ in found)
            if len(found) == 1:
                return Owed(uid, {key: value for key, value in said.items() if key != "uid"}, ids, group, said["uid"], binding)
            return Owed(uid, dict(text=ASKS[group] + "Many", count=len(found)), ids, group, "", binding)


def _paid(engine, row: Owed) -> None:
    from core.mail_friends import _put

    def write():
        with transaction(engine) as conn:
            reserve_write_lock(conn)
            if conn.execute(work.delete().where(work.c.kind.in_((KIND, QUESTION)), work.c.id.in_(row.ids))).rowcount and row.group:
                now = mail._now()
                _put(conn, asdict(row.binding), RUNG, row.group, {}, now, due=now + QUIET)

    retry_sqlite_write(write)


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
        session, text = await asyncio.to_thread(prepare)
        context = MessageContext(user_id="avibe", channel_id=session, platform="avibe",
                                 platform_specific={"agent_session_id": session})
        failures: list = []
        more = {} if row.asks is None else dict(metadata=dict(event=LETTER, letter=row.asks, **({"address": row.said["address"]} if row.asks else {})) if row.group == FIRST else dict(event=EVENT, contact_request=row.asks))
        name = row.id if len(row.ids) < 2 else hashlib.sha256(" ".join(sorted(row.ids)).encode()).hexdigest()[:32]
        await persist_agent_message_async(context, "notify", text, native_message_id=f"mail-key-changed:{name}", error_sink=failures, **more)
        if not failures:
            await asyncio.to_thread(_paid, engine, row)
    except Exception as exc:
        # Still owed, a later round tries again. Never log the message or the address.
        logging.getLogger(__name__).warning("Mail key notice: %s", type(exc).__name__)
