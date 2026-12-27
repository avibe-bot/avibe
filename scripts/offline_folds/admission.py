"""Controller binding only. One closed, drained, reported Hub call before the next.

No route or credential handling. A fresh private background context gets a fresh
stamp on entry to its stream, never one inherited from the foreground Turn.
"""
import asyncio
from contextlib import aclosing
from contextvars import ContextVar
from datetime import datetime, timezone

import httpx
from core.agent_core.ai.provider import Done, ProviderError
from bounds import Halt
from receipts import reconcile, snapshot, source_ok


_STAMP = ContextVar('trial_call', default=None)


class _Stream:
    def __init__(self, cancel):
        self.cancel = cancel


class Admission:
    def __init__(self, budget, allowed, gateway):
        self.budget = budget
        self.allowed = allowed
        self.gateway = gateway
        self.current = None
        self.counts = None
        self.calls = []

    def client(self):
        if httpx.__version__ != '0.29.0':
            self.budget.stop('client mismatch')
        return httpx.AsyncClient(timeout=None, trust_env=False, follow_redirects=False,
                                 event_hooks={'request': [self.before_send]})

    def latch(self):
        if not self.budget.stopped:
            self.budget.latch()
            self.budget.record('ambiguous')

    def check(self):
        if self.allowed() is not True:
            self.budget.stop('no clearance')
        self.budget.check()

    async def _dispatch(self):
        stamp = _STAMP.get()
        while True:
            if stamp is None or self.current is not stamp:
                self.budget.stop('unowned')
            self.check()
            if stamp.cancel.cancelled is not False:
                self.budget.stop('cancelled before send')
            if not self.allowed.pending():
                return
            await asyncio.sleep(.01)

    async def before_send(self, _):
        del _
        try:
            await self._dispatch()
            self.budget.before()  # fsync; refuses any retry/handback under this stamp
            await self._dispatch()  # recheck cancellation as well as freshness, clocks and cap
        except BaseException:
            self.latch()
            raise

    async def drained(self):
        gateway = self.gateway
        writer = gateway._usage_writer
        if writer.ledger is not gateway.usage:
            raise Halt('wrong ledger')
        async with asyncio.timeout(10):
            while gateway._turn_requests:
                await asyncio.sleep(.01)
            if await writer.drain(timeout=5) != 0:
                raise Halt('writer busy')
            result = await asyncio.to_thread(self._read)
            if gateway._turn_requests or writer.unpersisted != 0:
                raise Halt('not idle')
            return result

    def _read(self):
        return snapshot(*self.gateway.usage._window_rows(days=2, now=datetime.now(timezone.utc)))

    async def start(self):
        try:
            if self.counts is not None or self.budget.issued or self.current is not None:
                self.budget.stop('reopen')
            self.counts = await self.drained()
            self.check()
        except BaseException:
            self.latch()
            raise

    async def stream(self, events, *, model, source, protocol, kind, cancel):
        stamp = _Stream(cancel)
        try:
            self.check()
            if not source_ok(source) or cancel.cancelled is not False:
                self.budget.stop('invalid stream')
            if self.counts is None or self.current is not None or self.budget.active:
                self.budget.stop('overlap')
            self.current = stamp
            if self.counts != await self.drained():
                self.budget.stop('foreign delta')
            self.check()
            terminal = None
            async with aclosing(events):
                while True:
                    # RunScope may drive each __anext__ from a different task.
                    token = _STAMP.set(stamp)
                    try:
                        item = await anext(events, None)
                    finally:
                        _STAMP.reset(token)
                    if item is None:
                        break
                    if terminal is not None or isinstance(item, ProviderError):
                        self.budget.stop('failed or multiple terminals')
                    if isinstance(item, Done):
                        terminal = item
                    else:
                        yield item
            # Do not give Done back to the loop until the adapter has fully exited.
            if terminal is None or not self.budget.active:
                self.budget.stop('no terminal or admission')
            after = await self.drained()
            n = reconcile(self.counts, after, model, protocol, terminal.message.usage, source=source)
            # Settlement is distinct from permission to continue. No await or
            # intervening dispatch between the durable bill and the cap check.
            self.budget.settle(n, True)
            self.counts = after
            self.current = None
            self.calls.append((kind, n))
            self.budget.check()
            if cancel.cancelled:
                self.budget.stop('cancelled')
            self.check()
        except BaseException:
            self.latch()
            raise
        yield terminal
