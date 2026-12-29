"""The card in a partner's chat: a mail of its own that waits for its user's [send]. It stands where he spoke last, as every card.

The message only names the letter. What it says, to whom it goes and what became of it is read from the letter each time it
is shown, so there is one state, wherever he answers. Its line of text is what a notification and an older page show.
"""
from __future__ import annotations

import asyncio
import logging
import re

from core import mail_names

logger = logging.getLogger(__name__)
KEY = "mail_send"
_MARKS = str.maketrans("[]<>`", "［］＜＞＇")


def _inert(line: str) -> str:
    """The subject may be the words of whoever wrote to the partner. In the partner's chat they would be read as the partner's own:
    a link, a picture, a question for a secret, a file of this computer that is looked up and shown. Here they are letters and nothing else."""
    line = re.sub(r"\s+", " ", line).translate(_MARKS)
    return line.replace(":", "：") if "file:" in line.casefold() else line


async def post(engine, row, translate) -> bool:
    """The letter's number names the message: a crash between the two never shows it twice. A letter to another Avibe has no subject;
    its first line stands there instead."""
    from core.bots import bot_session_id
    from core.message_mirror import persist_agent_message_async
    from modules.im.base import MessageContext
    from storage import rooms

    session = bot_session_id(row.from_bot)

    def prepare() -> tuple[str, str]:
        with engine.connect() as conn:
            name = mail_names.called(conn, row.from_bot, translate("error.bots.mainBotDefaultName"))
            room = rooms.open_topic(conn, session, row.topic) or session  # He may have ended the topic since.
        return room, _inert(translate("mail.notice.asksToSend", name=name, address=row.to_addr, subject=row.subject))

    (room, text), failures = await asyncio.to_thread(prepare), []
    context = MessageContext(user_id="avibe", channel_id=room, platform="avibe", platform_specific={"agent_session_id": room})
    await persist_agent_message_async(context, "result", text, native_message_id=f"mail-send:{row.row_id}", metadata={KEY: row.row_id}, error_sink=failures)
    if failures:
        logger.warning("The card of a mail that waits could not be written")  # Never the words or the address.
    return not failures
