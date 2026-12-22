"""Lazy controller lane. Off has no timer, config read, custody import or helper."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from sqlalchemy import select

from config.v2_config import V2Config
from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane, RuntimeWorkSupervisor
from storage.models import state_meta
from storage.state_switches import _enabled

if TYPE_CHECKING:
    from core.mail_exchange import MailExchange
    from sqlalchemy.engine import Engine


class ExchangeWork:
    def __init__(self, engine: Engine, supervisor: RuntimeWorkSupervisor):
        self.engine = engine
        self.supervisor = supervisor
        self.service: MailExchange | None = None
        self.stopped = False
        self._timer = None
        self._wake = False

    def scan(self, *, limit, occupied, cursor):
        if self.stopped or occupied:
            return [], False
        with self.engine.connect() as conn:
            settings = dict(conn.execute(select(state_meta.c.key, state_meta.c.value_json).where(
                state_meta.c.key.in_(("experimental.mailbox", "mail.exchange")))).all())
        if self.service is None:
            if not _enabled(settings.get("experimental.mailbox")) and "mail.exchange" not in settings:
                return [], False
            # The lightweight network snapshot doesn't load any slot. A later
            # pairing is picked up by the supervisor's ordinary reconciliation.
            try:
                if not V2Config.read_network(recover=False).remote_access.vibe_cloud.runtime_credentials():
                    return [], False
            except Exception:
                return [], False
        return [RuntimeWorkItem("exchange", None, rearm_after_process=False)], False

    def _tick(self, wake: bool):
        from core.mail_exchange import MailExchange, State

        if self.service is None:
            self.service = MailExchange(self.engine)
        if self.stopped:
            return None, False
        delay = self.service.tick(wake=wake)
        if self.service.state == State.OFF:
            self.service = None
            return None, False
        return delay, self.service.state == State.READY

    async def process(self, item: RuntimeWorkItem) -> None:
        wake, self._wake = self._wake, False
        delay, active = await self.supervisor.run_sync(lambda: self._tick(wake))
        if self._timer:
            self._timer.cancel()
        if not self.stopped and delay is not None:
            self.supervisor.notify_lane_after(RuntimeWorkLane.MAIL_EXCHANGE, delay)
            if active:
                self._watch_sleep(time.time())

    def _watch_sleep(self, previous: float) -> None:
        # Some monotonic clocks stop in sleep. Check only the wall clock here,
        # never the config, transport or store. Coalesce with a due poll.
        if self.stopped:
            return
        now = time.time()
        if now - previous > 3:
            self._wake = True
            self.supervisor.notify(RuntimeWorkLane.MAIL_EXCHANGE)
        else:
            self._timer = asyncio.get_running_loop().call_later(1, self._watch_sleep, now)

    def stop(self) -> None:
        self.stopped = True
        if self._timer:
            self._timer.cancel()
        if self.service:
            self.service.stop.set()
