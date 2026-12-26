"""Tells the pages that a person's message went out to the model (``storage.seen_messages``)."""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime
import logging

from sqlalchemy.engine import Engine

from storage import messages_service, seen_messages
from storage.agent_session_rows import reserve_write_lock

logger = logging.getLogger(__name__)


def _record(engine: Engine, inputs: Sequence[str], at: str) -> list[dict]:
    with engine.connect() as conn:
        said = seen_messages.said(conn, inputs)
    if not said:
        return []  # Nothing a person wrote: no write.
    stamp = messages_service.canonical_message_timestamp(at)
    with engine.begin() as conn:
        reserve_write_lock(conn)
        moved = [mid for chat, mid in said.items() if seen_messages.went_out(conn, chat, mid, stamp)]
    with engine.connect() as conn:
        return [row for mid in moved if (row := messages_service.get_message(conn, mid)) and row.get("seen_at")]


def _waited(row: dict) -> float:
    sent, went = (datetime.fromisoformat(row[key].replace("Z", "+00:00")) for key in ("created_at", "seen_at"))
    return (went - sent).total_seconds()


async def inputs_went_out(engine: Engine, inputs: Sequence[str], at: str) -> None:
    """A request to the model left ``at`` with these inputs (Message ids, oldest first). A sign never costs the Turn."""
    from core.inbox_events import bus

    try:
        for row in await asyncio.to_thread(_record, engine, tuple(inputs), at):
            bus.publish("message.updated", row)
            logger.info("Seen: chat=%s message=%s %.1f s after it was sent", row["session_id"], row["id"], _waited(row))
    except Exception:
        logger.warning("Could not say that a message went out to the model", exc_info=True)
