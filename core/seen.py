"""Tells the pages that a request left with a person's message, and what a Turn's end means for it (``storage.seen_messages``)."""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, timezone
import logging
from threading import Thread
from typing import Any

from sqlalchemy.engine import Engine

from storage import messages_service, seen_messages, unanswered
from storage.agent_session_rows import reserve_write_lock

logger = logging.getLogger(__name__)


def _record(engine: Engine, inputs: Sequence[str], at: str, joined: bool = False) -> list[dict]:
    with engine.connect() as conn:
        said = seen_messages.said(conn, inputs)
    if not said:
        return []  # Nothing a person wrote: no write.
    stamp = messages_service.canonical_message_timestamp(at)
    with engine.begin() as conn:
        reserve_write_lock(conn)
        if joined:  # Their Turn may have ended since.
            said = seen_messages.said(conn, seen_messages.joined(conn, inputs)[0])
        moved = [mid for chat, mid in said.items() if seen_messages.went_out(conn, chat, mid, stamp)]
    with engine.connect() as conn:
        return [row for mid in moved if (row := messages_service.get_message(conn, mid)) and row.get("seen_at")]


def _waited(row: dict) -> float:
    sent, went = (datetime.fromisoformat(row[key].replace("Z", "+00:00")) for key in ("created_at", "seen_at"))
    return (went - sent).total_seconds()


def listen() -> None:
    """Every Turn of every backend says on the bus that it has ended, however it ends."""
    from core.inbox_events import bus
    from storage.db import get_cached_sqlite_engine

    def heard(event: str, data: Any) -> None:
        if event == "turn.end" and data.get("session_id"):
            Thread(target=_ended, args=(get_cached_sqlite_engine(), data["session_id"], data.get("turn_id")), name="seen-over", daemon=True).start()

    bus.subscribe_callback(heard)


def _ended(engine: Engine, session_id: str, turn_id: str | None) -> None:
    from core.inbox_events import bus

    told = turn_over(engine, session_id, turn_id)
    try:
        with engine.connect() as conn:  # The eyes stand on one message; what got no answer may be another, or of the Turn before.
            rows = [row for mid in unanswered.about(conn, turn_id) if mid not in told and (row := messages_service.get_message(conn, mid)) and row.get("unanswered")]
        for row in rows:
            bus.publish("message.updated", row)
    except Exception:
        logger.warning("Could not say in a topic that there was no answer", exc_info=True)


def turn_over(engine: Engine, session_id: str, turn_id: str | None = None) -> list[str]:
    """``turn_id``: the Turn that has ended. Without one: whatever this Agent is no longer at, for a reset forgets it. The
    messages the pages were told of."""
    from core.inbox_events import bus

    changed: list[str] = []
    try:
        with engine.connect() as conn:
            if not seen_messages.open_for(conn, session_id):
                return []  # As after most Turns: nobody waits for the writer's lock.
        with engine.begin() as conn:
            reserve_write_lock(conn)
            changed = seen_messages.turn_over(conn, session_id, turn_id)
        with engine.connect() as conn:
            rows = [row for mid in changed if (row := messages_service.get_message(conn, mid))]
        for row in rows:
            bus.publish("message.updated", row)
    except Exception:
        logger.warning("Could not say what the end of a Turn means for a message", exc_info=True)
    return changed


async def inputs_went_out(engine: Engine, inputs: Sequence[str], at: str, *, joined: bool = False) -> None:
    """A request to the model left ``at`` with these inputs (Message ids, oldest first). A sign never costs the Turn.
    ``joined``: a program took these Deliveries into its running Turn."""
    from core.inbox_events import bus

    try:
        for row in await asyncio.to_thread(_record, engine, tuple(inputs), at, joined):
            bus.publish("message.updated", row)
            logger.info("Seen: chat=%s message=%s %.1f s after it was sent", row["session_id"], row["id"], _waited(row))
    except Exception:
        logger.warning("Could not say that a message went out to the model", exc_info=True)


#: How long to look for the rows of an input whose program was quicker than the record of its receipt.
_NOT_YET = (0, 0.5, 2, 5)
_telling: set[asyncio.Task] = set()


def taken_into_the_turn(inputs: Sequence[str]) -> None:
    """A program says that it has taken these into its running Turn: Claude Code echoes them, Codex begins an item with them. The
    next request to its model holds them. It is noted beside the Turn, which does not wait for it."""
    if not inputs:
        return
    task = asyncio.get_running_loop().create_task(_taken_in(tuple(inputs), datetime.now(timezone.utc).isoformat()))
    _telling.add(task)
    task.add_done_callback(_telling.discard)


async def _taken_in(inputs: tuple[str, ...], at: str) -> None:
    from storage.db import get_cached_sqlite_engine

    def look(left: Sequence[str]) -> tuple[list[str], list[str]]:
        with engine.connect() as conn:
            return seen_messages.joined(conn, left)

    try:
        engine, left = get_cached_sqlite_engine(), list(inputs)
        for pause in _NOT_YET:
            await asyncio.sleep(pause)
            before = left
            stand, left = await asyncio.to_thread(look, before)
            if stand:
                await inputs_went_out(engine, [each for each in before if each not in left], at, joined=True)
            if not left:
                return
    except Exception:
        logger.warning("Could not say that a program took a message in", exc_info=True)
