"""The line to avibe.bot that a reading goes over, opened before it is needed.

A new one takes 0.45 s (2027-01-01), half of what somebody who pressed 「念出来」 waits for the first sound. So the page says
when the button for it comes into sight, and the press finds the line open.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import time
from typing import TYPE_CHECKING, AsyncIterator

if TYPE_CHECKING:
    import aiohttp  # Where it is used: the page's server starts without it.

logger = logging.getLogger(__name__)

#: How long it stays open unused. avibe.bot itself keeps one for more than 110 s.
_KEPT_SECONDS = 60


class CloudLine:
    def __init__(self) -> None:
        self._lines: aiohttp.TCPConnector | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._users = 0
        self._left = 0.0

    @asynccontextmanager
    async def use(self) -> AsyncIterator[aiohttp.TCPConnector]:
        """For one call, which takes the line that is open or opens its own."""
        import aiohttp

        if self._loop is not (loop := asyncio.get_running_loop()):
            self._lines, self._users, self._loop = None, 0, loop
        # By the clock on the wall: a computer that slept has lost its line, and the loop's own clock stood still meanwhile.
        if not self._users and not 0 <= time.time() - self._left <= _KEPT_SECONDS:
            await self.close()
        if self._lines is None:
            self._lines = aiohttp.TCPConnector(keepalive_timeout=_KEPT_SECONDS)
        self._users += 1
        try:
            yield self._lines
        finally:
            self._users -= 1
            self._left = time.time()

    async def open(self, base_url: str) -> None:
        """Has one ready for the next call. It carries no credential and no word; whether it worked only that call will feel."""
        import aiohttp

        try:
            async with self.use() as lines, aiohttp.ClientSession(
                    connector=lines, connector_owner=False, timeout=aiohttp.ClientTimeout(total=10)) as client:
                # A file at the edge: the soonest answer there is.
                async with client.get(base_url.rstrip("/") + "/robots.txt", allow_redirects=False) as answer:
                    await answer.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            logger.debug("No line to avibe.bot beforehand: %s", type(error).__name__)

    def distrust(self) -> None:
        """A call got no answer over it: the next one opens its own."""
        self._left = 0.0

    async def close(self) -> None:
        lines, self._lines = self._lines, None
        if lines is not None:
            await lines.close()
