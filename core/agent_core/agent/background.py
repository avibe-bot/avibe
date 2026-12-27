"""One controller's optional checkpoint work. No foreground request takes a permit."""
from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from contextlib import aclosing
from dataclasses import dataclass
from typing import AsyncContextManager, AsyncIterator, Awaitable, Callable

from core.agent_core.agent.checkpoint_work import Freeze
from core.agent_core.agent.lifecycle import RunAborted
from core.agent_core.agent.models import ModelRouter, ModelSelection
from core.agent_core.ai.provider import ProviderEvent
from core.agent_core.cancel import CancelToken
from core.agent_core.cloning import clone_tool_spec
from core.agent_core.tools.base import Tool, ToolSpec
from core.agent_core.tools.read import ReadTool

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Declaration:
    """Preserve the prefix, not the live Turn's reply, command and hosted-tool closures."""

    spec: ToolSpec

    async def execute(self, arguments, ctx):
        raise RuntimeError("A declaration cannot run")


def freeze_tools(tools: dict[str, Tool]) -> tuple[Tool, ...]:
    # DREAMING dispatches only read. Scratch operations use the PolicyGate's own descriptors.
    # Do not invoke a Turn's post-read script in a detached task or unwrap
    # the filter to return a potentially forbidden result. Keep the declaration.
    return tuple(tool if name == "read" and (type(tool) is ReadTool or getattr(tool, "checkpoint_read", False) is True)
                 else Declaration(clone_tool_spec(tool.spec)) for name, tool in tools.items())


@dataclass
class _Job:
    route: str
    cancel: CancelToken
    task: asyncio.Task
    owner: str
    base: Freeze | None
    fingerprint: Callable[[], str] | None
    queued: bool = False
    required: bool = False


class CheckpointLane:
    """A job outlives its starting Turn. Its sole handoff to a writer is the step journal."""

    def __init__(self, open_router: Callable[[str, ModelSelection], AsyncContextManager[ModelRouter]]) -> None:
        self.open_router = open_router
        self._jobs: dict[str, _Job] = {}
        self._slots = asyncio.Semaphore(3)
        self._closed = False
        self._paused: dict[tuple[str, str], float] = {}

    def active(self, session: str, route: str) -> bool:
        job = self._jobs.get(session)
        if job is None:
            return False
        if job.route != route:
            job.cancel.cancel("checkpoint route changed")
        return True

    def available(self, session: str, route: str) -> bool:
        return (not self._closed and session not in self._jobs
                and self._paused.get((session, route), 0) <= time.monotonic())

    def pause(self, session: str, route: str) -> None:
        now = time.monotonic()
        self._paused = {key: end for key, end in self._paused.items() if end > now}
        self._paused[session, route] = now + 300

    def start(self, session: str, route: str, cancel: CancelToken, run: Callable[[], Awaitable[bool]], *,
              owner: str = "", base: Freeze | None = None, fingerprint: Callable[[], str] | None = None) -> bool:
        if not self.available(session, route):
            return False

        async def execute() -> None:
            try:
                if not cancel.cancelled and await run():
                    return
            except (RunAborted, asyncio.CancelledError):
                if cancel.reason != "checkpoint deadline":
                    return
            except Exception as exc:
                logger.warning("Private checkpoint interrupted: %s", type(exc).__name__)
            finally:
                self._jobs.pop(session, None)
            # A bad Source must not buy a new checkpoint on every tool result.
            self.pause(session, route)

        # Neither request capture nor Turn-local tool/transport state crosses this boundary.
        task = contextvars.Context().run(asyncio.create_task, execute())
        self._jobs[session] = _Job(route, cancel, task, owner, base, fingerprint)
        return True

    def required(self, session: str) -> _Job | None:
        """Only the work in progress can save a wait. Take back unsent steps at the ordinary door."""
        job = self._jobs.get(session)
        if job and job.queued:
            job.cancel.cancel("checkpoint needed now")
        return job

    async def wait_required(self, session: str) -> None:
        # Validation awaits the journal and projection. A running step may
        # have yielded its slot during either await. Recheck atomically with
        # setting required; subsequent steps see the flag before admission.
        job = self.required(session)
        if job is None:
            return
        job.required = True
        timer = asyncio.get_running_loop().call_later(900, job.cancel.cancel, "checkpoint deadline")
        try:
            await self.join(session)
        finally:
            timer.cancel()
            job.required = False

    async def stream(
        self, stream: AsyncIterator[ProviderEvent], cancel: CancelToken,
        *, current: Callable[[], Awaitable[bool]] | None = None, session: str = "",
    ) -> AsyncIterator[ProviderEvent]:
        # Yield between calls, including on retry/backoff. The RunScope owns this reader,
        # so cancellation while queued also removes its waiter from the semaphore.
        async with aclosing(stream):
            job = self._jobs.get(session)
            if job:
                if job.required and self._slots.locked():
                    cancel.cancel("checkpoint needed now")
                    raise RunAborted()
                job.queued = True
            async with self._slots:
                if job:
                    job.queued = False
                if cancel.cancelled or (current and not await current()):
                    raise RunAborted()
                timer = asyncio.get_running_loop().call_later(900, cancel.cancel, "checkpoint deadline")
                try:
                    async for event in stream:
                        yield event
                finally:
                    timer.cancel()

    async def join(self, session: str) -> None:
        job = self._jobs.get(session)
        if job is not None:
            await asyncio.shield(job.task)

    async def retire(self, session: str) -> None:
        if job := self._jobs.get(session):
            job.cancel.cancel("checkpoint disabled")
            await asyncio.shield(job.task)

    async def close(self) -> None:
        self._closed = True
        jobs = tuple(self._jobs.values())
        for job in jobs:
            job.cancel.cancel("service stopping")
        await asyncio.gather(*(job.task for job in jobs), return_exceptions=True)
