"""The card in a partner's chat: a mail of its own that waits for its user's [send].

The message only names the letter. What it says, to whom it goes and what became of it is read from the letter each time it
is shown, so there is one state, wherever he answers. Its line of text is what a notification and an older page show.
"""
from __future__ import annotations

import asyncio
import logging

from core import mail_names

logger = logging.getLogger(__name__)
KEY = "mail_send"


async def post(engine, row, translate) -> bool:
    """The letter's number names the message: a crash between the two never shows it twice."""
    from core.bots import bot_session_id
    from core.message_mirror import persist_agent_message_async
    from modules.im.base import MessageContext

    def prepare() -> str:
        with engine.connect() as conn:
            called = mail_names._bots(conn).get(row.from_bot)
        name = called or (translate("error.bots.mainBotDefaultName") if row.from_bot == "main" else row.from_bot)
        return translate("mail.notice.asksToSend", name=name, address=row.to_addr, subject=row.subject)

    text, session, failures = await asyncio.to_thread(prepare), bot_session_id(row.from_bot), []
    context = MessageContext(user_id="avibe", channel_id=session, platform="avibe", platform_specific={"agent_session_id": session})
    await persist_agent_message_async(context, "result", text, native_message_id=f"mail-send:{row.row_id}", metadata={KEY: row.row_id}, error_sink=failures)
    if failures:
        logger.warning("The card of a mail that waits could not be written")  # Never the words or the address.
    return not failures
