"""The cards in a partner's chat about its mail: one that waits for its user's [send], and somebody it would like to have in his Contacts. They
stand where he spoke last, as every card.

The message only names the letter. What it says, to whom it goes and what became of it is read from the letter each time it
is shown, so there is one state, wherever he answers. Its line of text is what a notification and an older page show.
"""
from __future__ import annotations

import asyncio
import logging
import re

from core import mail_names

logger = logging.getLogger(__name__)
KEY, PROPOSAL = "mail_send", "mail_proposal"
_MARKS = str.maketrans("[]<>`", "［］＜＞＇")


def _inert(line: str) -> str:
    """The subject may be the words of whoever wrote to the partner. In the partner's chat they would be read as the partner's own:
    a link, a picture, a question for a secret, a file of this computer that is looked up and shown. Here they are letters and nothing else."""
    line = re.sub(r"\s+", " ", line).translate(_MARKS)
    return line.replace(":", "：") if "file:" in line.casefold() else line


async def post(engine, row, translate) -> bool:
    """A letter to another Avibe has no subject; its first line stands there instead."""
    said = dict(address=row.to_addr, subject=row.subject)
    return await _card(engine, row.from_bot, row.topic, f"mail-send:{row.row_id}", {KEY: row.row_id}, lambda name: translate("mail.notice.asksToSend", name=name, **said), translate)


async def propose(engine, uid: str, bot: str, address: str, topic, translate) -> bool:
    """``uid``: the proposal. Whether that address stands in his Contacts by now is read there; the message says only which one it was."""
    return await _card(engine, bot, topic, f"mail-propose:{uid}", {PROPOSAL: uid, "address": address}, lambda name: translate("mail.notice.friendProposed", name=name, address=address), translate)


async def _card(engine, bot, topic, number: str, facts: dict, text, translate) -> bool:
    """``number`` names the message: a crash between the two never shows it twice."""
    from core.message_mirror import persist_agent_message_async
    from modules.im.base import MessageContext
    from storage import rooms
    from storage.agent_session_rows import bot_session_id_for_handle

    def prepare() -> tuple[str, str]:
        with engine.connect() as conn:
            session = bot_session_id_for_handle(conn, bot)
            name = mail_names.called(conn, bot, translate("error.bots.mainBotDefaultName"))
            room = rooms.open_topic(conn, session, topic) or session  # He may have ended the topic since.
        return room, _inert(text(name))

    (room, line), failures = await asyncio.to_thread(prepare), []
    context = MessageContext(user_id="avibe", channel_id=room, platform="avibe", platform_specific={"agent_session_id": room})
    await persist_agent_message_async(context, "result", line, native_message_id=number, metadata=facts, error_sink=failures)
    if failures:
        logger.warning("A card about mail could not be written")  # Never the words or the address.
    return not failures
