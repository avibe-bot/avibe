"""Tells the pages that a person's message went out to the model, and when nothing came of it (``storage.seen_messages``)."""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, timezone
import logging
from threading import Thread
from typing import Any

from sqlalchemy.engine import Engine

from storage import messages_service, seen_messages
from storage.agent_session_rows import reserve_write_lock

logger = logging.getLogger(__name__)
#: What the running Turn of each Agent has taken in so far: the last message of a person in each chat. After a crash
#: nothing is known and the eyes stay; his next message moves them anyway.
_taken: dict[str, tuple[Engine, dict[str, str]]] = {}
_listens = False


def _record(engine: Engine, session_id: str, inputs: Sequence[str], at: str) -> list[dict]:
    with engine.connect() as conn:
        said = seen_messages.said(conn, inputs)
    if not said:
        return []  # Nothing a person wrote: no write.
    _taken.setdefault(session_id, (engine, {}))[1].update(said)
    stamp = messages_service.canonical_message_timestamp(at)
    with engine.begin() as conn:
        reserve_write_lock(conn)
        moved = [mid for chat, mid in said.items() if seen_messages.went_out(conn, chat, mid, stamp)]
    with engine.connect() as conn:
        return [row for mid in moved if (row := messages_service.get_message(conn, mid)) and row.get("seen_at")]


def _waited(row: dict) -> float:
    sent, went = (datetime.fromisoformat(row[key].replace("Z", "+00:00")) for key in ("created_at", "seen_at"))
    return (went - sent).total_seconds()


def _turn_ended(event: str, data: Any) -> None:
    """Every Turn of every backend says so on the bus, however it ends."""
    if event == "turn.end" and (taken := _taken.pop(data.get("session_id"), None)):
        Thread(target=over, args=(data["session_id"], *taken), name="seen-over", daemon=True).start()


def over(session_id: str, engine: Engine, said: dict[str, str]) -> None:
    from core.inbox_events import bus

    try:
        with engine.connect() as conn:
            if not any(seen_messages.unanswered(conn, *each) for each in said.items()):
                return  # As a rule he has his answer: no write.
        now = messages_service.canonical_message_timestamp(datetime.now(timezone.utc).isoformat())
        with engine.begin() as conn:
            reserve_write_lock(conn)
            # What a Stop put back may have gone out again by now. The next Turn notes it before it asks for the lock.
            again = _taken.get(session_id, (engine, {}))[1]
            quiet = [mid for chat, mid in said.items() if again.get(chat) != mid and seen_messages.over(conn, chat, mid, now)]
        with engine.connect() as conn:
            rows = [row for mid in quiet if (row := messages_service.get_message(conn, mid))]
        for row in rows:
            bus.publish("message.updated", row)
    except Exception:
        logger.warning("Could not say that nothing came of a message", exc_info=True)


async def inputs_went_out(engine: Engine, session_id: str, inputs: Sequence[str], at: str) -> None:
    """A request to the model of this Agent left ``at`` with these inputs (Message ids, oldest first). A sign never costs the Turn."""
    from core.inbox_events import bus

    global _listens
    try:
        if not _listens:
            _listens = True
            bus.subscribe_callback(_turn_ended)
        for row in await asyncio.to_thread(_record, engine, session_id, tuple(inputs), at):
            bus.publish("message.updated", row)
            logger.info("Seen: chat=%s message=%s %.1f s after it was sent", row["session_id"], row["id"], _waited(row))
    except Exception:
        logger.warning("Could not say that a message went out to the model", exc_info=True)
