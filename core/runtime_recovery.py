"""PR3 supervisor handlers that re-enter existing guarded durable owners."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from core.runtime_work import OUTAGE_RECHECK_SECONDS, RuntimeWorkItem, RuntimeWorkLane

if TYPE_CHECKING:
    from core.session_turns import RuntimeDeliveryObservation, SessionTurnManager
    from storage.background import SQLiteBackgroundTaskStore


class SessionDeliveryRecoveryHandler:
    def __init__(self, manager: "SessionTurnManager") -> None:
        self.manager = manager
        self._outage_rechecks: dict[str, float] = {}
        self._behind: set[str] = set()  # Held only because another stood before them at the last look.
        self._released: dict[str, tuple[int, float]] = {}  # Words whose model had come: how often, and not again before.

    def _now(self) -> float:
        supervisor = getattr(self.manager.controller, "runtime_work_supervisor", None)
        return supervisor._monotonic() if supervisor is not None else time.monotonic()

    def scan(
        self,
        *,
        limit: int,
        occupied: frozenset[str],
        cursor: str | None = None,
    ) -> tuple[list[RuntimeWorkItem], bool]:
        now, rechecks = self._now(), self._outage_rechecks
        deferred = frozenset(delivery for delivery, deadline in rechecks.items() if deadline > now)
        supervisor = getattr(self.manager.controller, "runtime_work_supervisor", None)
        if deferred and supervisor is not None:
            # The alarm rings for the earliest of them, and a pass that looks at nobody would set no other.
            supervisor.notify_lane_after(
                RuntimeWorkLane.SESSION_DELIVERIES, min(rechecks[each] for each in deferred) - now)
        observations, has_more = self.manager.scan_runtime_delivery_recovery(
            limit=limit,
            occupied=occupied,
            cursor=cursor,
            deferred_outage_ids=deferred,
        )
        items = [
            # A head held for its owner's explicit retry only moves the cursor:
            # re-entering it would find nothing to start, back off and rescan
            # it every second until that retry.
            RuntimeWorkItem(
                observation.session_id,
                observation,
                # A complete Session page has no tail to poll. A later queue
                # hint or a failed guard's deadline owns the next pass.
                rearm_after_process=False,
                cursor_only=observation.awaits_input or (
                    observation.awaits_explicit_retry and not observation.waits_for_a_model
                ) or (
                    (observation.outage_route is not None or observation.waits_for_a_model) and observation.delivery_id in deferred
                ),
            )
            for observation in observations
        ]
        if not has_more:
            # On the last page a held head must not leave the cursor behind it:
            # no worker re-arms the lane for it, so the next wake would scan
            # only the Sessions after it and miss earlier ones.
            while items and items[-1].cursor_only:
                items.pop()
        return items, has_more

    async def process(self, item: RuntimeWorkItem) -> bool:
        observation = item.observation
        tries, not_before = self._released.get(observation.delivery_id, (0, 0))
        if (observation.waits_for_a_model and not_before <= self._now()
                and await self.manager.release_to_its_model(observation)):
            # Refused once more for want of a model, it would fail, and say so, every few seconds. Each time it waits longer.
            now = self._now()
            self._released = {each: seen for each, seen in self._released.items() if seen[1] > now - 3600} | {
                observation.delivery_id: (tries + 1, now + min(60 * 2 ** tries, 3600))}
            supervisor = getattr(self.manager.controller, "runtime_work_supervisor", None)
            if supervisor is not None:
                supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
            return True
        if (observation.outage_route is not None or observation.waits_for_a_model) and observation.delivery_id is not None:
            if observation.outage_route is not None and await self.manager.recover_outage_head(observation):
                # One has gone. Whoever waited only because it stood before them may be looked at again.
                # A scan in its thread may be reading: replaced, never changed.
                self._outage_rechecks = {
                    delivery: deadline for delivery, deadline in self._outage_rechecks.items() if delivery not in self._behind}
                self._behind = set()
                return True
            now = self._now()
            looked_at = {observation.delivery_id, *self.manager.behind_in_turn}
            self._behind |= self.manager.behind_in_turn
            self.manager.behind_in_turn = set()
            self._outage_rechecks = {
                delivery: deadline for delivery, deadline in self._outage_rechecks.items() if deadline > now
            } | dict.fromkeys(looked_at, now + OUTAGE_RECHECK_SECONDS)
            supervisor = getattr(self.manager.controller, "runtime_work_supervisor", None)
            if supervisor is not None:
                supervisor.notify_lane_after(RuntimeWorkLane.SESSION_DELIVERIES, OUTAGE_RECHECK_SECONDS)
                # One more look after recording the hold, so that this partition
                # can admit its runnable successor without waiting for the clock.
                supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES)
            return True
        return await self.manager.recover_runtime_delivery_observation(observation)


class FallbackRequestRecoveryHandler:
    """Recover only claimed pre-execution fallback Runs; never admit queued Runs."""

    def __init__(
        self,
        store: "SQLiteBackgroundTaskStore",
        *,
        live_claims: Callable[[], frozenset[str]] | None = None,
        partition_key: Callable[[dict[str, Any]], str] | None = None,
    ) -> None:
        self.store = store
        self._live_claims = live_claims or frozenset
        self._partition_key = partition_key or (
            lambda row: str(row["id"])
        )

    def scan(
        self,
        *,
        limit: int,
        occupied: frozenset[str],
        cursor: str | None = None,
    ) -> tuple[list[RuntimeWorkItem], bool]:
        live_claims = self._live_claims()
        rows, has_more = self.store.scan_claimed_pre_execution_runs(
            limit=limit,
            # Store exclusion is by Run id. Supervisor occupancy is by the
            # canonical execution partition and is applied after mapping below.
            occupied=live_claims,
            cursor=cursor,
        )
        return [
            RuntimeWorkItem(
                self._partition_key(row),
                row,
                cursor_key=str(row["id"]),
            )
            for row in rows
        ], has_more

    async def process(self, item: RuntimeWorkItem) -> bool:
        return await asyncio.to_thread(self.process_sync, item)

    def process_sync(self, item: RuntimeWorkItem) -> bool:
        row = item.observation
        if str(row["id"]) in self._live_claims():
            return True
        return self.store.recover_claimed_pre_execution_run(
            run_id=str(row["id"]),
            expected_status=str(row["status"]),
            expected_updated_at=str(row["updated_at"]),
        )
