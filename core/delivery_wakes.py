"""Bounded Controller handoff to the existing persisted-Delivery dispatcher.

These are single wake attempts, not request observers or retry workers. SQLite
and SessionTurnManager own admission, ordering and outcomes. A failed wake leaves
its reservation available for an explicit exact submission retry.
"""
from __future__ import annotations

import asyncio
from collections import deque
import logging


class DeliveryWakes:
    def __init__(self, dispatch, *, limit: int = 128):
        self.dispatch, self.limit = dispatch, limit
        self.pending: set[tuple[str, str]] = set()
        self.queues: dict[str, deque[str]] = {}
        self.workers: dict[str, asyncio.Task] = {}
        self.closed = False

    def submit(self, session_id: str, delivery_id: str) -> bool:
        key = session_id, delivery_id
        if self.closed:
            return False
        if key in self.pending:
            return True
        if len(self.pending) >= self.limit:
            return False
        self.pending.add(key)
        self.queues.setdefault(session_id, deque()).append(delivery_id)
        if session_id not in self.workers:
            self.workers[session_id] = asyncio.create_task(
                self._drain(session_id), name="reserved-delivery-wake")
        return True

    async def _drain(self, session_id: str) -> None:
        queue = self.queues[session_id]
        try:
            while queue:
                delivery_id = queue[0]
                try:
                    response = await self.dispatch({
                        "session_id": session_id, "user_message_id": delivery_id})
                    if getattr(response, "status_code", 200) >= 400:
                        logging.getLogger(__name__).warning("Reserved Delivery wake unconfirmed")
                except Exception:
                    logging.getLogger(__name__).warning("Reserved Delivery wake unconfirmed")
                finally:
                    queue.popleft()
                    self.pending.discard((session_id, delivery_id))
        finally:
            for delivery_id in queue:
                self.pending.discard((session_id, delivery_id))
            self.queues.pop(session_id, None)
            self.workers.pop(session_id, None)

    async def close(self) -> None:
        """Stop local attempts; durable accepted/reserved work remains in SQLite."""
        self.closed = True
        tasks = list(self.workers.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()
        self.queues.clear()
        self.workers.clear()
