"""A deadline must not turn the caller's Stop into an ordinary timeout."""

import asyncio

import pytest

from core import async_timeouts


@pytest.mark.parametrize("absolute", [False, True])
async def test_deadline_expires_in_the_waiting_task_but_propagates_stop(absolute):
    loop = asyncio.get_running_loop()

    def budget(seconds):
        if absolute:
            return async_timeouts.timeout_at(loop.time() + seconds)
        return async_timeouts.timeout(seconds)

    owner = asyncio.current_task()
    with pytest.raises(asyncio.TimeoutError):
        async with budget(0):
            assert asyncio.current_task() is owner
            await asyncio.sleep(0)

    async def waiting():
        async with budget(60):
            await asyncio.Event().wait()

    task = asyncio.create_task(waiting())
    await asyncio.sleep(0)  # Enter the deadline before the caller cancels.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
