"""Bounded Controller handoff to the existing persisted-Delivery dispatcher.

These are single wake attempts, not request observers or retry workers. SQLite
and SessionTurnManager own admission, ordering and outcomes. A failed wake leaves
its reservation available for an explicit exact submission retry.
"""
from __future__ import annotations

import asyncio
import logging


class DeliveryWakes:
    def __init__(self, dispatch, *, limit: int = 128):
        self.dispatch, self.limit = dispatch, limit
        self.pending: dict[tuple[str, str], asyncio.Task] = {}
        self.closed = False

    def submit(self, session_id: str, delivery_id: str) -> bool:
        key = session_id, delivery_id
        if self.closed:
            return False
        if key in self.pending:
            return True
        if len(self.pending) >= self.limit:
            return False
        # Every ingress reaches the shared admission owner immediately. A
        # Surface-only queue would let later Web input overtake this Delivery.
        self.pending[key] = asyncio.create_task(
            self._wake(key), name="reserved-delivery-wake")
        return True

    async def _wake(self, key: tuple[str, str]) -> None:
        session_id, delivery_id = key
        try:
            response = await self.dispatch({
                "session_id": session_id, "user_message_id": delivery_id})
            if getattr(response, "status_code", 200) >= 400:
                logging.getLogger(__name__).warning("Reserved Delivery wake unconfirmed")
        except Exception:
            logging.getLogger(__name__).warning("Reserved Delivery wake unconfirmed")
        finally:
            self.pending.pop(key, None)

    async def close(self) -> None:
        """Stop local attempts; durable accepted/reserved work remains in SQLite."""
        self.closed = True
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()
