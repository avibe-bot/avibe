"""Lazy controller lane. Off has no timer, config read, custody import or helper."""

from __future__ import annotations

import hashlib
import json
import socket
import time
from ipaddress import ip_address
from typing import TYPE_CHECKING

from sqlalchemy import select

from config.v2_config import V2Config
from core import mail_key_notices
from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane, RuntimeWorkSupervisor
from storage.models import state_meta
from core.mail_names import letters_released, open_generation

if TYPE_CHECKING:
    from core.mail_exchange import MailExchange
    from sqlalchemy.engine import Engine

_SAMPLE = 3.0


def _links() -> frozenset | None:
    """Local link/address changes only. No connectivity probe or DNS lookup."""
    import psutil

    try:
        up = {name for name, stats in psutil.net_if_stats().items() if stats.isup}
        links = set()
        for name, addresses in psutil.net_if_addrs().items():
            if name not in up:
                continue
            for addr in addresses:
                if addr.family not in (socket.AF_INET, socket.AF_INET6):
                    continue
                try:
                    ip = ip_address(addr.address)
                except ValueError:
                    continue
                if not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast):
                    links.add((name, addr.address))
        return frozenset(links)
    except (OSError, RuntimeError, psutil.Error):
        return None


def binding_tag(origin: str, instance: str) -> str:
    return hashlib.sha256(f"{origin}\0{instance}".encode()).hexdigest()


def registration_known(conn, config: V2Config, label: str) -> bool:
    cloud = config.remote_access.vibe_cloud
    if not cloud.is_runtime_paired():
        return False
    origin = cloud.backend_url.strip().rstrip("/")
    instance = cloud.instance_id.strip()
    raw = conn.scalar(select(state_meta.c.value_json).filter_by(key="mail.exchange"))
    data = read_marker(raw)
    return bool(data.get("withdraw") and not data.get("deleting") and data.get("registered_label") == label
                and data.get("binding") == binding_tag(origin, instance))


def registered(conn, config: V2Config) -> bool:
    """Whether avibe.bot has had this Avibe's key since a mailbox was opened here, be it under an earlier name of the Avibe: from then on an address is
    one that works. Until then it is shown nowhere, for nobody reaches it (the owner, 12-29)."""
    cloud = config.remote_access.vibe_cloud
    data = read_marker(conn.scalar(select(state_meta.c.value_json).filter_by(key="mail.exchange")))
    return bool(cloud.is_runtime_paired() and data.get("withdraw") and not data.get("deleting") and data.get("registered_label")
                and data.get("binding") == binding_tag(cloud.backend_url.strip().rstrip("/"), cloud.instance_id.strip()))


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
    def __init__(self, engine: Engine, supervisor: RuntimeWorkSupervisor, translate=None):
        self.engine = engine
        self._translate = translate
        self._key_notice = None
        self.supervisor = supervisor
        self.service: MailExchange | None = None
        self.beside = []  # The lanes beside this one. They end with it.
        self.stopped = False
        self._hint = self._handled = None
        self._friends = self._checked = None
        self._due = self._sweep_at = 0.0
        self._generation: str | None = None
        self._resume_pending = self._links_pending = False
        self._last_idle = 0.0
        self._sample: tuple[float, float] | None = None
        self._links: frozenset | None = None

    def hint(self) -> None:
        # Loop-owned publication. A worker consumes exactly its snapshot, so
        # notification during a scan or a pull cannot clear a subsequent wake.
        if not self.stopped:
            self._friends = object()

    def wake(self) -> None:
        if not self.stopped:
            self._hint = object()
            self.supervisor.notify(RuntimeWorkLane.MAIL_EXCHANGE)

    def _resumed(self, elapsed: float) -> bool:
        # On macOS monotonic pauses in sleep; compare against a clock that
        # includes it. Also handle systems where both clocks keep advancing.
        previous = self._sample
        now = time.monotonic()
        self._sample = elapsed, now
        resumed = False
        if previous:
            gap = elapsed - previous[0]
            # A suspended VM or container may advance both clocks. Ignore
            # ordinary worker jitter in that case.
            resumed = gap - (now - previous[1]) > .5 or elapsed - self._last_idle >= 30
        self._last_idle = elapsed
        links = _links()
        if links is not None:
            self._links_pending |= self._links is not None and bool(links - self._links)
            self._links = links
        return resumed or self._links_pending

    def scan(self, *, limit, occupied, cursor):
        if self.stopped or occupied:
            return [], False
        idle = False
        with self.engine.connect() as conn:
            if not letters_released(conn):
                self.service = None
                self._generation = None
                return [], False
            generation = open_generation(conn)
            if generation != self._generation:
                self._generation = generation
                self._due = 0.0
                self._resume_pending = True
            ready = self.service is not None and self.service.state == "ready"
            if not ready:
                # After reset no pairing or mailbox may remain. Expire local
                # history without starting the service or opening a key.
                from core import mail, mail_quiet
                now = mail._now()
                marker = select(state_meta.c.value_json).filter_by(key="mail.exchange").scalar_subquery()
                raw, due = conn.execute(select(marker, mail_quiet.due(now).exists())).one()
                idle = self.service is None and generation is None and not read_marker(raw).get("withdraw")
            else:
                due = False
        if due and not self.stopped:
            from storage.agent_session_rows import reserve_write_lock
            from storage.db import _is_sqlite_busy
            try:
                with mail.transaction(self.engine) as conn:
                    reserve_write_lock(conn)
                    if self.stopped or not letters_released(conn):
                        return [], False
                    mail_quiet.expire(conn, mail._now())
            except Exception as exc:
                if not _is_sqlite_busy(exc):
                    raise
        if not ready and not self.stopped and time.monotonic() >= self._sweep_at:
            # A ready exchange does this itself. An interrupted receive leaves files that no expiry ever names.
            from core import mail_files

            mail_files.sweep(self.engine)
            self._sweep_at = time.monotonic() + 3600
        if idle or self.stopped:
            return [], False
        if self.service is None:
            # The lightweight network snapshot doesn't load any slot. A later
            # pairing is picked up by the supervisor's ordinary reconciliation.
            try:
                if not V2Config.read_network(recover=False).remote_access.vibe_cloud.is_runtime_paired():
                    return [], False
            except Exception:
                return [], False
        return [RuntimeWorkItem("exchange", None, rearm_after_process=False)], False

    def _tick(self) -> float | None:
        if self.stopped:
            return None
        from core.mail_exchange import MailExchange, State, suspend_elapsed

        if self.service is None:
            self.service = MailExchange(self.engine)
        elapsed = suspend_elapsed()
        self._resume_pending |= self._resumed(elapsed)
        hint = self._hint
        wake = self._resume_pending or hint is not self._handled
        friends = self._friends
        if friends is not self._checked:
            wake = wake or self.service.friends_dirty()
            self._checked = friends
        if self.stopped:
            return None
        if not wake and elapsed < self._due:
            return min(_SAMPLE, self._due - elapsed)
        delay = self.service.tick(wake=wake, links_back=self._links_pending)
        self._key_notice = self.service.key_notice()
        # Time spent doing work is not an idle gap. Keep the clock sample
        # across the tick, though: the machine can sleep during a pull too.
        self._last_idle = suspend_elapsed()
        if self.service.lane_busy:
            self._due = 0
            return delay
        self._resume_pending = self._links_pending = False
        self._handled = hint
        if self.service.state == State.OFF:
            self.service = self._sample = self._links = None
            self._due = 0
            # A reopen can arrive while withdrawal still owns the lane.
            with self.engine.connect() as conn:
                return 1 if letters_released(conn) and open_generation(conn) is not None else None
        self._due = suspend_elapsed() + min(30, delay)
        return min(_SAMPLE, delay)

    async def process(self, item: RuntimeWorkItem) -> None:
        delay = await self.supervisor.run_sync(self._tick)
        row, self._key_notice = self._key_notice, None
        if row and self._translate and not self.stopped:
            await mail_key_notices.deliver(self.engine, row, self._translate)
        if not self.stopped and delay is not None:
            if self._hint is not self._handled or self._friends is not self._checked:
                delay = min(1, delay)
            self.supervisor.notify_lane_after(RuntimeWorkLane.MAIL_EXCHANGE, delay)

    def stop(self) -> None:
        self.stopped = True
        service = self.service
        if service:
            service.stop.set()
        for lane in self.beside:
            lane.close()
