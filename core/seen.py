"""Tells the pages that a person's message went out to the model (``storage.seen_messages``)."""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, timezone
import logging

from sqlalchemy.engine import Engine

from config.json_time import utc_now_iso_z
from storage import messages_service, seen_messages
from storage.agent_session_rows import reserve_write_lock

logger = logging.getLogger(__name__)


def _record(engine: Engine, inputs: Sequence[str], at: str) -> list[dict]:
    with engine.connect() as conn:
        said = seen_messages.said(conn, inputs)
    if not said:
        return []  # Nothing a person wrote: no write.
    with engine.begin() as conn:
        reserve_write_lock(conn)
        moved = [mid for chat, mid in said.items() if seen_messages.went_out(conn, chat, mid, at)]
        return [row for mid in moved if (row := messages_service.get_message(conn, mid))]


async def inputs_went_out(engine: Engine, inputs: Sequence[str]) -> None:
    """A request to the model leaves with these inputs (Message ids, oldest first). A sign never costs the Turn."""
    at = utc_now_iso_z(timespec="microseconds")
    try:
        rows = await asyncio.to_thread(_record, engine, tuple(inputs), at)
    except Exception:
        logger.warning("Could not record that a message went out to the model", exc_info=True)
        return
    from core.inbox_events import bus

    for row in rows:
        waited = datetime.now(timezone.utc) - datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        logger.info("Seen: chat=%s message=%s %.1f s after it was sent", row["session_id"], row["id"], waited.total_seconds())
        bus.publish("message.updated", row)
