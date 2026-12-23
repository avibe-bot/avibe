"""Lazy controller lane. Off has no timer, config read, custody import or helper."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sqlalchemy import select

from config.v2_config import V2Config
from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane, RuntimeWorkSupervisor
from storage.models import state_meta
from storage.state_switches import _enabled

if TYPE_CHECKING:
    from core.mail_exchange import MailExchange
    from sqlalchemy.engine import Engine


def read_marker(raw: str | None) -> dict:
    """Ignore future fields. An unreadable obligation is not evidence of Off."""
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
        if (isinstance(data, dict) and isinstance(data.get("binding"), str) and len(data["binding"]) == 64
                and type(data.get("withdraw")) is bool):
            return data
    except (ValueError, RecursionError, TypeError):
        pass
    return {"withdraw": True}


class ExchangeWork:
    def __init__(self, engine: Engine, supervisor: RuntimeWorkSupervisor):
        self.engine = engine
        self.supervisor = supervisor
        self.service: MailExchange | None = None
        self.stopped = False
        self.hint = self.handled = None

    def recheck(self) -> None:
        self.hint = object()
        self.supervisor.notify(RuntimeWorkLane.MAIL_EXCHANGE)

    def snapshot(self) -> dict:
        from dataclasses import asdict

        service = self.service
        return asdict(service.observation) if service and not self.stopped else {}

    def scan(self, *, limit, occupied, cursor):
        if self.stopped or occupied:
            return [], False
        if self.service is None:
            with self.engine.connect() as conn:
                settings = dict(conn.execute(select(state_meta.c.key, state_meta.c.value_json).where(
                    state_meta.c.key.in_(("experimental.mailbox", "mail.exchange")))).all())
            if not _enabled(settings.get("experimental.mailbox")) and not read_marker(settings.get("mail.exchange")).get("withdraw"):
                return [], False
            # The lightweight network snapshot doesn't load any slot. A later
            # pairing is picked up by the supervisor's ordinary reconciliation.
            try:
                if not V2Config.read_network(recover=False).remote_access.vibe_cloud.runtime_credentials():
                    return [], False
            except Exception:
                return [], False
        return [RuntimeWorkItem("exchange", None, rearm_after_process=False)], False

    def _tick(self) -> float | None:
        from core.mail_exchange import MailExchange, State

        if self.service is None:
            self.service = MailExchange(self.engine)
        if self.stopped:
            return None
        hint = self.hint
        delay = self.service.tick(recheck=hint is not self.handled)
        if self.service.lane_busy:
            return delay  # A submit held the lock; no hint was consumed.
        self.handled = hint
        if self.hint is not hint:
            return 1
        if self.service.state == State.OFF:
            self.service = None
            return None
        return delay

    async def process(self, item: RuntimeWorkItem) -> None:
        delay = await self.supervisor.run_sync(self._tick)
        if not self.stopped and delay is not None:
            self.supervisor.notify_lane_after(RuntimeWorkLane.MAIL_EXCHANGE, delay)

    def stop(self) -> None:
        self.stopped = True
        service = self.service
        if service:
            service.stop.set()
            service.lookup_stop.set()
