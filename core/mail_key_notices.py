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
import json
import logging
from typing import NamedTuple

from sqlalchemy import select

from core import mail
from core.mail import transaction
from storage.agent_session_rows import reserve_write_lock
from storage.db import retry_sqlite_write
from storage.models import mail_friend_work as work

KIND = "key_notice"


class Owed(NamedTuple):
    id: str
    said: dict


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


def settle(conn, scope, instance) -> None:
    conn.execute(work.delete().filter_by(**scope, kind=KIND, slot=instance))


def owed(engine, binding):
    """At most one a round, so that a ring never waits for more than one message."""
    from core import mail_own

    with engine.connect() as conn:
        for row in conn.execute(select(work.c.id, work.c.slot, work.c.payload_json).filter_by(**asdict(binding), kind=KIND).order_by(work.c.due_at)).all():
            said = json.loads(row.payload_json)
            if text := mail_own.notice(conn, asdict(binding), row.slot, said.get("text", "mail.notice.keyChanged")):
                return Owed(row.id, dict(said, text=text))


def _paid(engine, uid) -> None:
    def write():
        with transaction(engine) as conn:
            reserve_write_lock(conn)
            conn.execute(work.delete().filter_by(id=uid, kind=KIND))

    retry_sqlite_write(write)


async def deliver(engine, row, translate) -> None:
    """The row's ID names the message: a crash between the two never tells it twice."""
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
        await persist_agent_message_async(context, "notify", text, native_message_id=f"mail-key-changed:{row.id}",
                                          error_sink=failures)
        if not failures:
            await asyncio.to_thread(_paid, engine, row.id)
    except Exception as exc:
        # Still owed, a later round tries again. Never log the message or the address.
        logging.getLogger(__name__).warning("Mail key notice: %s", type(exc).__name__)
