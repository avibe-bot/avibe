"""Public liveness: bounded, loop-owned reads, never cached admission or proof."""

import asyncio
from contextvars import ContextVar, copy_context

from anyio.lowlevel import RunVar
from starlette.responses import Response

from core.daemon_pool import DaemonPool

# A hung read must not hold shutdown either. Reserve one slot each for the
# single-flight phase and binding reads, apart from request-specific checks.
_observers = DaemonPool(2, thread_name_prefix='health-observe')
_checks = DaemonPool(4, thread_name_prefix='health-check')
_local_hooks = DaemonPool(1, thread_name_prefix='health-loopback')
BUDGET_SECONDS = 2.5
_active = ContextVar('_health_request', default=False)
loopback = ContextVar('_health_loopback', default=False)


class _Reads:
    def __init__(self):
        self.migrating = False
        self.next_check = 0.0
        self.phase = None
        self.binding = None
        self.slots = asyncio.Semaphore(4)
        self.local = asyncio.Semaphore(1)


_reads = RunVar('_health_reads')


def _current() -> _Reads:
    state = _reads.get(None)
    if state is None:
        state = _Reads()
        _reads.set(state)
    return state


async def run_hook(func, *args, **kwargs):
    # Even a stalled proof or remote config read must leave the direct
    # loopback hooks (which need neither) free to run.
    if loopback.get():
        return await _run(_local_hooks, _current().local, func, args, kwargs)
    return await offload(func, *args, **kwargs)


def active() -> bool:
    return _active.get()


async def offload(func, *args, **kwargs):
    """Preserve normal dispatch outside GET /health, including for shared IPC code."""
    if not _active.get():
        return await asyncio.to_thread(func, *args, **kwargs)
    return await _run(_checks, _current().slots, func, args, kwargs)


async def _run(pool, slots, func, args, kwargs):
    # Timeouts must not let new jobs accumulate behind stalled workers.
    await slots.acquire()
    context = copy_context()
    try:
        check = asyncio.wrap_future(pool.submit(lambda: context.run(func, *args, **kwargs)))
    except Exception:
        slots.release()
        raise

    def finished(future):
        slots.release()
        future.exception()  # Also consume failures after the request timed out.

    check.add_done_callback(finished)
    return await asyncio.shield(check)


async def position(read):
    state = _current()
    if state.binding is None or state.binding[0].done():
        # Check the worker's future, not just the loop's copy: a new request
        # must not reuse a completed read awaiting callback delivery.
        job = _observers.submit(read)
        result = asyncio.wrap_future(job)
        state.binding = job, result

        def finished(future):
            if state.binding is not None and state.binding[0] is job:
                state.binding = None
            future.exception()

        result.add_done_callback(finished)
    return await asyncio.shield(state.binding[1])


async def payload() -> dict[str, str]:
    from vibe import runtime

    state = _current()
    loop = asyncio.get_running_loop()

    def observed(future):
        state.phase = None
        try:
            value = future.result()
        except Exception:
            return  # Failed observation cannot change the last known phase.
        if value is not None:
            state.migrating = value

    if loop.time() >= state.next_check and state.phase is None:
        state.next_check = loop.time() + 1
        try:
            state.phase = asyncio.wrap_future(_observers.submit(runtime.database_migration_observation))
        except RuntimeError:
            pass  # Worker unavailable: the previous observation still stands.
        else:
            state.phase.add_done_callback(observed)
            # Only the initiating request waits, never for a stuck filesystem.
            await asyncio.wait({state.phase}, timeout=.04)
    return {'status': 'ok', 'phase': 'database_migrating'} if state.migrating else {'status': 'ok'}


class HealthBudget:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        # A pipelined request can inherit the previous request's context from
        # send(), before its finally block runs. Bind both flags on every entry.
        health = scope['type'] == 'http' and scope['method'] == 'GET' and scope['path'] == '/health'
        token = _active.set(health)
        local = loopback.set(False)
        try:
            if health:
                await self._bounded(scope, receive, send)
            else:
                await self.app(scope, receive, send)
        finally:
            loopback.reset(local)
            _active.reset(token)

    async def _bounded(self, scope, receive, send):
        # A stalled read is cut here. A page process that is only slow must still answer 200: `ui_server_compatible` waits
        # three seconds, and stops a live one that says anything else. So the budget ends just below that, and an answer that
        # has begun is let finish.
        started = False

        async def forward(message):
            nonlocal started
            started = True
            await send(message)

        answer = asyncio.ensure_future(self.app(scope, receive, forward))
        try:
            await asyncio.wait({answer}, timeout=BUDGET_SECONDS)
            if started or answer.done():
                return await answer
        finally:
            answer.cancel()  # Nothing, once it is done.
        await asyncio.wait({answer})
        if not started:
            await Response(status_code=503, headers={'Cache-Control': 'no-store'})(scope, receive, send)
