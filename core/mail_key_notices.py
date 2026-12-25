"""One message to the person when a friend's mail key changed.

Letters with that friend stop at once, and until now only a line in the contacts
page said so: a partner's letters stayed away without a word to its user. The
debt is written with the stop, in the same transaction, and paid into the
workspace-notifications Session, where failed background work is reported too.
"""
from __future__ import annotations

import asyncio
import json
import logging

from sqlalchemy import select

from core.mail import transaction
from storage.models import mail_friend_work as work

KIND = "key_notice"


def owe(conn, scope, friend, now) -> None:
    from core.mail_friends import _put

    # A friend that is blocked is silent already; its owner asked for that.
    if not friend.blocked_at:
        address = f"{friend.name}@{friend.label}" if friend.name else friend.label
        _put(conn, scope, KIND, friend.instance_id, dict(address=address), now, due=now)


def settle(conn, scope, instance) -> None:
    conn.execute(work.delete().filter_by(**scope, kind=KIND, slot=instance))


def owed(engine) -> list:
    with engine.connect() as conn:
        return conn.execute(select(work.c.id, work.c.payload_json).filter_by(kind=KIND).order_by(
            work.c.due_at).limit(20)).all()


def _paid(engine, uid) -> None:
    with transaction(engine) as conn:
        conn.execute(work.delete().filter_by(id=uid, kind=KIND))


async def deliver(engine, rows, translate) -> None:
    """The row's ID names the message: a crash between the two never tells it twice."""
    from core.message_mirror import persist_agent_message_async
    from core.storage_notices import _workspace_session
    from modules.im.base import MessageContext

    try:
        session = await asyncio.to_thread(_workspace_session, translate("harness.notice.workspaceSession"))
        context = MessageContext(user_id="avibe", channel_id=session, platform="avibe",
                                 platform_specific={"agent_session_id": session})
        for row in rows:
            address = json.loads(row.payload_json)["address"]
            failures: list = []
            await persist_agent_message_async(context, "notify", translate("mail.notice.keyChanged", address=address),
                                              native_message_id=f"mail-key-changed:{row.id}", error_sink=failures)
            if failures:
                return  # Still owed. The next round tries again.
            await asyncio.to_thread(_paid, engine, row.id)
    except Exception as exc:
        # Never the message or the address. A letter must not fail over its notice.
        logging.getLogger(__name__).warning("Mail key notice: %s", type(exc).__name__)
