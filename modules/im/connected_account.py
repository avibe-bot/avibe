"""Ephemeral, allowlisted IM account facts. Never serialize an SDK response."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from core.agent_input import im_name

logger = logging.getLogger(__name__)
_LOOKUP_SECONDS = 3.0
_IDENTITY_RETRY_SECONDS = 5.0


def account_fact(
    platform: str, *, workspace_name=None, workspace_id=None, bot_name=None, bot_username=None, bot_id=None,
) -> dict[str, str] | None:
    fields = {}
    for key, value in (("workspace_name", workspace_name), ("bot_name", bot_name), ("bot_username", bot_username)):
        if isinstance(value, str) and (name := im_name(value).encode("utf-8", "ignore").decode().strip()):
            fields[key] = name
    if not fields:
        return None
    for key, value in (("workspace_id", workspace_id), ("bot_id", bot_id)):
        if type(value) in (str, int) and 0 < len(str(value)) <= 80 and str(value).isprintable() and im_name(value) == str(value):
            fields[key] = str(value)
    return {"platform": platform, **fields, "verified_at": datetime.now(timezone.utc).isoformat()}


class AccountStatus:
    """Updated on the adapter loop. The controller reads only the replaced, never mutated snapshot."""

    def __init__(self) -> None:
        self.value: dict[str, str] | None = None
        self._task: asyncio.Task | None = None
        self._recovery: asyncio.Task | None = None

    def clear(self) -> None:
        self.value = None
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._recovery is not None:
            self._recovery.cancel()
            self._recovery = None

    def refresh(
        self, platform: str, lookup: Callable[[], Awaitable[dict[str, str] | None]],
        *, missing_identity: Callable[[], bool] | None = None,
    ) -> None:
        self.clear()

        async def recover_routing() -> None:
            # Native routing needs the bot's ID even when the optional status lookup
            # failed. Use the transport's normal timeout; never publish a late result.
            delay = _IDENTITY_RETRY_SECONDS
            while missing_identity and missing_identity():
                await asyncio.sleep(delay)
                try:
                    await lookup()
                except Exception as exc:
                    logger.debug("%s routing identity unavailable: %s", platform, type(exc).__name__)
                delay = min(60.0, delay * 2)

        async def resolve() -> None:
            try:
                result = await asyncio.wait_for(lookup(), timeout=_LOOKUP_SECONDS)
                if self._task is asyncio.current_task():
                    self.value = result
            except Exception as exc:
                # SDK errors may include credentials or provider response bodies.
                logger.debug("%s account lookup failed: %s", platform, type(exc).__name__)
            if self._task is asyncio.current_task() and missing_identity and missing_identity():
                self._recovery = asyncio.create_task(recover_routing())

        self._task = asyncio.create_task(resolve())

    async def wait_for_identity(self) -> None:
        """Messages needing the adapter's native bot ID share the in-flight call."""
        task = self._task
        if task is not None and not task.done():
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
