"""Bound a single controller-owned task. A deadline never stops the API or restarts work."""
import asyncio
from dataclasses import dataclass

from schedule_fixed import DRAIN


@dataclass(frozen=True)
class Status:
    complete: bool
    drained: bool
    issued: int
    inclusive: int


def _consume(task):
    if not task.cancelled():
        task.exception()  # collect, never inspect or disclose


async def supervise(work, budget, allowed, idle):
    # Work includes all chain setup, all six chains and the binding's own teardown.
    # The deadline starts in Budget.__init__, not at the first HTTP request.
    task = asyncio.create_task(work)
    task.add_done_callback(_consume)
    completed = False
    drained = False
    try:
        while not task.done():
            budget.check()
            if allowed() is not True:
                budget.stop('withdrawn')
            await asyncio.wait((task,), timeout=min(.25, max(0, budget.left())))
        budget.check()
        completed = not task.cancelled() and task.result() is True and allowed() is True
    except Exception as exc:
        import traceback
        from pathlib import Path
        if task.done() and not task.cancelled() and task.exception() is not None:
            exc = task.exception()
        print('PROOF stop', type(exc).__name__, [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-12:]], flush=True)
        completed = False
    finally:
        # Latch synchronously before requesting cancellation. A late handler may
        # settle its bill, but cannot obtain another admission even if clocks move.
        try:
            w, m = budget.latch()  # first STOP, before any stop reason persistence
            def left():
                wall, mono = budget.clock.now()
                return min(budget.clock.left(DRAIN), w + 240 - wall, m + 240 - mono)
            if not task.done():
                task.cancel()
            budget.record('end' if completed else 'halt')
            while not task.done():
                remaining = left()
                if remaining <= 0:
                    break
                await asyncio.wait((task,), timeout=min(.25, remaining))
            ready = task.done() and left() > 0 and idle() is True and not budget.active and left() > 0
            budget.record('idle check' if ready else 'drain unknown')
            drained = ready and left() > 0
        except Exception:
            if not task.done():
                task.cancel()
            drained = False
    return Status(completed and drained, drained, budget.issued, budget.spent)
