"""Lazy controller lane. Off has no timer, config read, custody import or helper."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from sqlalchemy import select

from config.v2_config import V2Config
from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane, RuntimeWorkSupervisor
from storage.models import state_meta
from core.mail_names import letters_released, open_generation

if TYPE_CHECKING:
    from core.mail_exchange import MailExchange
    from sqlalchemy.engine import Engine


def binding_tag(origin: str, instance: str) -> str:
    return hashlib.sha256(f"{origin}\0{instance}".encode()).hexdigest()


def registration_known(conn, config: V2Config, label: str) -> bool:
    credentials = config.remote_access.vibe_cloud.runtime_credentials()
    if not credentials:
        return False
    raw = conn.scalar(select(state_meta.c.value_json).filter_by(key="mail.exchange"))
    data = read_marker(raw)
    return bool(data.get("withdraw") and not data.get("deleting") and data.get("registered_label") == label
                and data.get("binding") == binding_tag(*credentials[:2]))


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

    def scan(self, *, limit, occupied, cursor):
        if self.stopped or occupied:
            return [], False
        with self.engine.connect() as conn:
            if not letters_released(conn):
                self.service = None
                return [], False
            if self.service is None and open_generation(conn) is None:
                marker = conn.scalar(select(state_meta.c.value_json).filter_by(key="mail.exchange"))
                if not read_marker(marker).get("withdraw"):
                    return [], False
        if self.service is None:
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
        delay = self.service.tick()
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
