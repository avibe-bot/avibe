"""The single owner of Vibey's settlement outside a Turn.

Settlement outside a Turn is T2 (open tool calls) and T3 admission (accepted inputs
no run consumed). Settled-job cleanup (J5) is independent bookkeeping scheduled
only after readiness. The controller holds one
``VibeyRecovery`` and so at most one recovery task, whose passes run on the
adapter the controller registered at startup. Every pass re-derives its
candidates from the rows, so a retry picks up whatever the last pass left
unsettled.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

# A pass that left Sessions unsettled is retried after 5 s, 30 s, 2 min, then every 10 min.
RETRY_DELAYS_S = (5.0, 30.0, 120.0)
RETRY_PERIOD_S = 600.0


class VibeyRecovery:
    def __init__(self, controller: Any) -> None:
        self._controller = controller
        self._task: Optional[asyncio.Task] = None
        # Serializes every pass, immediate or retried, and the scheduling around it, so
        # two passes never run at once (a start racing a retry).
        self._lock = asyncio.Lock()

    @property
    def retrying(self) -> bool:
        """Whether some Session is still unsettled and a retry is pending."""
        return self._task is not None and not self._task.done()

    async def start(self) -> list[str]:
        """Retire any pending retry, run one pass now, and keep retrying while Sessions stay unsettled.

        The entry point at startup. Under the lock a pending retry is only ever
        sleeping or waiting for the lock, never mid-pass, so it is retired without
        interrupting a write and there are never two passes at once. Returns the
        Sessions this pass left unsettled.
        """
        async with self._lock:
            await self.stop()
            unsettled = await self._pass()
            if unsettled and not self.retrying:
                self._task = asyncio.create_task(self._retry(), name="vibey-agent-recovery")
        return unsettled

    async def settle_session(self, session_id: str) -> bool:
        """Settle one Session now, a running job handed to its Watch: ``True`` once it settled.

        The Turn owner asks before it settles a Turn a restart cut without continuing it, so
        that Turn's notice names the Watches (T2 before T4). Serialized with every pass; a
        failure is retried like any unsettled Session.
        """
        async with self._lock:
            try:
                unsettled = await self._controller.agent_service.agents["vibey"].recover_runtime_state(session_id)
            except Exception:
                logger.exception("Vibey could not settle Session %s", session_id)
                unsettled = [session_id]
        if unsettled:
            self.ensure()
        return not unsettled

    def ensure(self) -> None:
        """A Turn could not settle something (a returned input it failed to admit): retry it."""
        if not self.retrying:
            self._task = asyncio.create_task(self._retry(), name="vibey-agent-recovery")

    async def stop(self) -> None:
        """Stop retrying and close the legacy scan; the next start recovers again."""
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        agents = getattr(getattr(self._controller, "agent_service", None), "agents", {})
        stop_lookup = getattr(agents.get("vibey"), "stop_legacy_job_lookup", None)
        if callable(stop_lookup):
            await stop_lookup()

    async def _retry(self) -> None:
        # No kill fail-safe: a transient DB or Watch failure must not kill a user's command,
        # whose own wrapper deadline still bounds it.
        for attempt in itertools.count():
            await asyncio.sleep(RETRY_DELAYS_S[attempt] if attempt < len(RETRY_DELAYS_S) else RETRY_PERIOD_S)
            async with self._lock:
                unsettled = await self._pass()
            if not unsettled:
                logger.info("Vibey recovery settled every Session")
                return
            logger.error("Vibey recovery could not settle Sessions %s; retrying", ", ".join(unsettled))

    async def _pass(self) -> list[str]:
        try:
            return await self._controller.agent_service.agents["vibey"].recover_runtime_state()
        except Exception:
            logger.exception("Vibey recovery pass failed")
            return ["*"]
