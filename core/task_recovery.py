"""UTC discovery and pacing. The Run, never this cache, owns the interval."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from core.scheduled_restart import scheduled_restart_pending
from storage.background import resolve_run_at
from storage.harness_delivery import TASK_IDLE_LIMIT
from storage.task_recovery import CronFire, discover, recovery_load, resolve

logger = logging.getLogger(__name__)
_RECHECK = timedelta(seconds=30)


class TaskRecovery:
    def __init__(self, service):
        self.service = service
        self.definitions, self.due, self.pending = {}, {}, {}
        self.previous = self.last = None
        self.baseline = datetime.min.replace(tzinfo=timezone.utc)
        self.seed_pending = False
        self.activation = None
        self.confirmed = True  # Standalone schedulers have no install boundary.

    async def prepare(self):
        from storage import task_clock

        now = datetime.fromisoformat(task_clock.utc_now_iso())
        if self.activation is None:
            self.confirmed = False
        self.activation = min(self.activation or now, now)
        self.seed_pending = True
        engine = self.service.store.sqlite_backend.engine
        stamp, complete = await self.service._run_runtime_sync(
            task_clock.seed_cron_clocks, engine, self.activation.isoformat())
        if stamp:
            baseline = datetime.fromisoformat(stamp)
            if baseline.tzinfo is None:
                raise ValueError('Invalid scheduler recovery baseline')
            changed = not self.confirmed or self.baseline != baseline
            self.baseline = baseline
            self.confirmed = True
            if changed and self.service._job_reconcile_applied[0] is not None:
                self.due.clear()
                try:
                    await self.service._reconcile_jobs_off_loop()
                except Exception:
                    self.confirmed = False  # Retry both the read and the skipped registrations.
                    raise
        self.seed_pending = not complete

    def before_activation(self, due):
        from storage import task_clock

        # The live callback may beat the next UTC poll after a backward step.
        floor = self.baseline if self.confirmed else self.activation
        return due <= floor and floor <= datetime.fromisoformat(task_clock.utc_now_iso())

    def deferred(self, task):
        # Until a successful read, elapsed dates are neither missed nor runnable.
        if not self.confirmed and task.schedule_type == 'at':
            try:
                return resolve_run_at(task.run_at, task.timezone) <= self.activation
            except (TypeError, ValueError, KeyError):
                pass
        return False

    def sync(self, tasks):
        active = {}
        for task in tasks:
            if not task.enabled or task.retired_at:
                continue
            if task.schedule_type == 'cron':
                active[task.id] = task
            elif task.schedule_type == 'at' and not task.has_command:
                try:
                    due = resolve_run_at(task.run_at, task.timezone)
                    if due > self.baseline and datetime.fromisoformat(task.updated_at) <= due:
                        active[task.id] = task
                except (TypeError, ValueError, KeyError):
                    continue  # Leave malformed dates to the scheduler's registration error path.
        for key, prior in self.definitions.items():
            if key not in active or active[key].updated_at != prior.updated_at:
                self.due.pop(key, None)
                self.pending.pop(key, None)
        self.definitions = active

    def _slot(self, sid, key, definition):
        if sid:
            return self.service._canonical_session_lock(sid, key)
        return self.service._normalize_session_key(key) if key else definition

    def _load(self, now, sessions):
        owners, busy = recovery_load(self.service.request_store.sqlite_backend.engine, now, sessions)
        return [self._slot(*owner) for owner in owners], busy, scheduled_restart_pending()

    async def _steps(self, steps):
        while (result := await self.service._run_runtime_sync(next, steps, False)) is None:
            await asyncio.sleep(0)
        return result

    async def resolve(self, key, facts, command):
        engine = self.service.request_store.sqlite_backend.engine
        baseline = self.baseline
        if not self.confirmed:
            # A committed Run can reach claim before the startup retry. A
            # transient read failure must not erase its outage interval.
            from storage.task_clock import recovery_start

            baseline = await self.service._run_runtime_sync(recovery_start, engine, self.activation)
        return await self._steps(resolve(engine, key, facts, command, baseline))

    async def run(self):
        while self.service._running and self.service._owns_service_instance():
            try:
                if self.seed_pending:
                    await self.prepare()
                await self.poll(datetime.now(timezone.utc))
            except Exception:
                logger.exception('Scheduled recovery pass failed')
            # Monotonic timers stop during suspend. Resample UTC after at most five awake seconds.
            await asyncio.sleep(5)

    async def poll(self, now):
        service = self.service
        if not self.confirmed:
            return
        if now < self.baseline:
            await self.prepare()
        if self.previous and now < self.previous:
            self.due.clear()
            self.pending.clear()
        self.previous = now
        keys = list(self.definitions)
        if self.last in keys:
            pos = keys.index(self.last) + 1
            keys = keys[pos:] + keys[:pos]
        load = None

        async def slots():
            nonlocal load
            if load is None:
                sessions = [t.session_id for t in self.definitions.values() if t.session_id]
                load = await service._run_runtime_sync(self._load, now, sessions)
            return load

        for key in keys:
            task = self.definitions.get(key)
            if not task or self.due.get(key, now) > now:
                continue
            try:
                date = task.schedule_type == 'at'
                if date:
                    due = resolve_run_at(task.run_at, task.timezone).astimezone(timezone.utc)
                    if due <= self.baseline:
                        continue
                    if due > now:
                        self.due[key] = due
                        continue
                if key in self.pending:
                    occupied, busy, holding = await slots()
                    if holding or len(occupied) >= 2:
                        continue
                    if task.session_id in busy and key in self.pending and now - self.pending[key] < timedelta(minutes=10):
                        self.due[key] = now + _RECHECK
                        continue
                fire = None if date else await self._steps(discover(
                    service.request_store.sqlite_backend.engine, task, now, self.baseline))
                if self.definitions.get(key) is not task:
                    continue
                if not date and not isinstance(fire, CronFire):
                    self.pending.pop(key, None)
                    self.due[key] = fire or now + _RECHECK
                    continue
                paced = now - due > TASK_IDLE_LIMIT if date else fire.paced
                if paced:
                    occupied, busy, holding = await slots()
                    since = self.pending.setdefault(key, now)
                    if holding or len(occupied) >= 2:
                        continue
                    slot = await service._run_runtime_sync(self._slot, task.session_id, task.session_key, key)
                    if slot in occupied or (task.session_id in busy and now - since < timedelta(minutes=10)):
                        self.due[key] = now + _RECHECK
                        continue
                if self.definitions.get(key) is not task or not service._owns_service_instance():
                    continue
                queued = await service._admit_recovered(task, fire, paced)
                self.pending.pop(key, None)
                if self.definitions.get(key) is task:
                    self.due[key] = fire.next_due if queued and fire else now + _RECHECK
                if queued and paced:
                    self.last = key
                    occupied.append(slot)
            except Exception:
                self.due[key] = now + _RECHECK
                logger.exception('Scheduled recovery failed for definition_id=%s', key)
