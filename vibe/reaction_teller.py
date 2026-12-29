"""Tells a partner what a person put on a message, once it is no longer his to change (``core.reactions``)."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging

from sqlalchemy.engine import Engine

from core import reactions
from storage.agent_session_rows import reserve_write_lock
from storage.background import run_update_event_transaction

logger = logging.getLogger(__name__)

#: After a failure, or when a clock was set back.
_LOOK_AGAIN_SECONDS = 30.0


class ReactionTeller:
    """One waiter for all of them. What is owed stands in the database, so a restart in between loses nothing."""

    def __init__(self, engine: Callable[[], Engine | None]) -> None:
        self._engine = engine
        self._changed = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None

    def wake(self) -> None:
        """From any thread: a route that is no coroutine runs in a worker, and the event belongs to the loop that waits for it."""
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._changed.set)

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._loop, self._changed = asyncio.get_running_loop(), asyncio.Event()
            self._task = asyncio.create_task(self._serve(), name="reaction-teller")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _serve(self) -> None:
        while True:
            self._changed.clear()
            try:
                wait = await self.tell()
            except Exception:
                logger.warning("Could not tell of a reaction yet", exc_info=True)
                wait = _LOOK_AGAIN_SECONDS
            try:
                await asyncio.wait_for(self._changed.wait(), None if wait is None else min(wait, _LOOK_AGAIN_SECONDS))
            except asyncio.TimeoutError:
                pass

    async def tell(self) -> float | None:
        from vibe import internal_client

        told, wait = await asyncio.to_thread(self._due)
        for delivery in told:
            try:
                await internal_client.dispatch_async({"session_id": delivery["session_id"], "user_message_id": delivery["id"]})
            except Exception as exc:
                # It is a durable input by now, and the controller's recovery takes it.
                logger.warning("Wake unconfirmed for the reaction %s: %s", delivery["id"], type(exc).__name__)
        return wait

    def _due(self) -> tuple[list[dict], float | None]:
        engine = self._engine()
        if engine is None:
            return [], None  # Nothing is owed yet, and the first reaction wakes this.
        with engine.connect() as conn:
            wait = reactions.next_due(conn)
        if wait is None or wait > 0:
            return [], wait
        with run_update_event_transaction(engine) as conn:
            reserve_write_lock(conn)
            return reactions.tell_due(conn)
