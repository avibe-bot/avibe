"""Controller-owned Live Activity lifecycle and bounded relay publisher."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from email.utils import parsedate_to_datetime
import json
import logging
import time
from typing import Any, Callable

from sqlalchemy.engine import Engine

from sqlalchemy import select

from core.web_push import send_live_activity_update
from storage import live_activity_service as store, web_push_service
from storage.db import (
    create_sqlite_engine,
    get_cached_sqlite_engine,
    is_migration_lock_held_by_current_thread,
)
from storage.models import live_activity_trackings as tracks

logger = logging.getLogger(__name__)


class LiveActivityService:
    def __init__(
        self,
        *,
        engine: Engine | None = None,
        clock: Callable[[], float] = time.time,
        sender: Callable[..., None] = send_live_activity_update,
        pending_question: Callable[[str], bool] | None = None,
    ) -> None:
        if engine is not None:
            self.engine = engine
            self._owns_engine = False
        elif is_migration_lock_held_by_current_thread():
            self.engine = create_sqlite_engine(synchronous_full=True)
            self._owns_engine = True
        else:
            self.engine = get_cached_sqlite_engine()
            self._owns_engine = False
        self.clock = clock
        self._started_at = int(clock())
        self.sender = sender
        self.pending_question = pending_question or (lambda _sid: False)
        self._lock = asyncio.Lock()
        self._task = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="live-activity-publisher")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        if self._owns_engine:
            self.engine.dispose()

    async def _run(self):
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("Live Activity publisher sweep failed")
            await asyncio.sleep(5)

    async def handle(
        self, operation: str, owner: str, activity_id: str, payload: dict, *, authorization: dict | None = None
    ) -> dict[str, Any]:
        async with self._lock:
            sid = payload.get("session_id")
            if not sid and activity_id:
                row = await asyncio.to_thread(self._read, activity_id)
                sid = row["session_id"] if row else None
            person = await asyncio.to_thread(self._person, sid) if sid else None
            pending = bool(person and self.pending_question(person))
            return await self._joined_worker(
                self._handle, operation, owner, activity_id, payload, pending, authorization
            )

    def _read(self, activity_id):
        with self.engine.connect() as conn:
            return store.get(conn, activity_id)

    def _person(self, session_id: str) -> str | None:
        with self.engine.connect() as conn:
            person, _ = store.resolve_person(conn, session_id)
            return person

    def _handle(self, operation, owner, activity_id, payload, pending, authorization):
        now = int(self.clock())
        if operation in ("turn", "get"):
            # Pin a real SQLite read snapshot across all SELECTs without taking a writer lock.
            with self.engine.connect() as conn:
                conn.exec_driver_sql("BEGIN DEFERRED")
                try:
                    result = store.handle(conn, operation, owner, activity_id, payload, now, pending)
                    if operation == "get" and result["body"].get("activity", {}).get("stop_reason") == "expired":
                        conn.commit()
                    else:
                        conn.rollback()
                    return result
                except Exception:
                    conn.rollback()
                    raise

        precomputed = None
        has_precomputed = False
        if operation == "put" and isinstance(payload, dict) and payload.get("scope") == "partner":
            # Check authority (config-backed) and partner busy state in a read-only
            # BEGIN DEFERRED snapshot BEFORE opening the short writer transaction.
            sid = payload.get("session_id")
            tid = payload.get("turn_id")
            if isinstance(sid, str) and isinstance(tid, str):
                context = None
                if owner != "local" and authorization is not None:
                    from core.web_push_notifications import (
                        _resolve_owner_authorization_decisions,
                        WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA,
                    )
                    decisions = _resolve_owner_authorization_decisions(
                        {WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA: [authorization]},
                        allow_sync_retry=False,
                    )
                    decision = decisions.get(owner)
                    if decision is None or not decision.authorized:
                        return store.response(404, error="session_not_found")
                    context = decision.context
                with self.engine.connect() as conn:
                    conn.exec_driver_sql("BEGIN DEFERRED")
                    try:
                        _, is_partner = store.resolve_person(conn, sid)
                        if not is_partner:
                            return store.response(400, error="invalid_request")
                        try:
                            store.authorize_session(conn, sid, authorization_context=context)
                        except LookupError:
                            return store.response(404, error="session_not_found")
                        existing = store.get(conn, activity_id) if isinstance(activity_id, str) else None
                        precomputed = store.snapshot(
                            conn,
                            sid,
                            now,
                            pending,
                            tid,
                            scope="partner",
                            started_at=existing["started_at"] if existing else None,
                            last_busy_at=existing.get("last_busy_at") if existing else None,
                            last_turn_id=existing.get("last_turn_id") if existing else None,
                            partner_mode="track" if existing else "put",
                        )
                        has_precomputed = True
                    finally:
                        conn.rollback()

        with self.engine.begin() as conn:
            if operation == "put":
                # Short writer transaction: checks only enrollment and tracking row state.
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            result = store.handle(
                conn,
                operation,
                owner,
                activity_id,
                payload,
                now,
                pending,
                precomputed_state=precomputed,
                has_precomputed_state=has_precomputed,
            )
            if operation == "put" and result["body"].get("activity"):
                store.update(conn, activity_id, authorization_json=json.dumps(authorization))
            return result

    def _rows(self):
        with self.engine.connect() as conn:
            return [dict(row) for row in conn.execute(select(tracks).where(tracks.c.status == "tracking")).mappings()]

    async def tick(self) -> None:
        for row in await asyncio.to_thread(self._rows):
            async with self._lock:
                person = await asyncio.to_thread(self._person, row["session_id"])
                pending = bool(person and self.pending_question(person))
                prepared = await self._joined_worker(self._prepare, row["activity_id"], pending)
                if prepared is None:
                    continue
                body, subscription, decision = prepared
                # The lock is held through the bounded send, but no DB transaction is.
                # Shield/join the worker on cancellation: a replacement publisher may not
                # overtake a still-running HTTP request during controller shutdown.
                await self._joined_worker(self._deliver, row["activity_id"], subscription, body, decision)

    @staticmethod
    async def _joined_worker(operation, *args):
        """Keep the controller lock until a cancelled request's DB/HTTP worker finishes."""
        task = asyncio.create_task(asyncio.to_thread(operation, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    def _prepare(self, activity_id, pending):
        now = int(self.clock())
        # Step 1: read row, check authority, and compute partner/turn state under
        # an explicit BEGIN DEFERRED read snapshot (zero SQLite writer lock held).
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN DEFERRED")
            try:
                row = store.get(conn, activity_id)
                if row is None or row["status"] != "tracking":
                    return None
                stop_reason: str | None = None
                state = None
                subscription = None
                if now >= row["expires_at"]:
                    stop_reason = "expired"
                else:
                    subscription = store.subscription(conn, row["owner_user_key"], row["push_registration_id"])
                    if subscription is None:
                        stop_reason = "registration_unavailable"
                decision = None
                if stop_reason is None:
                    context = None
                    if row["owner_user_key"] != "local":
                        from core.web_push_notifications import (
                            _resolve_owner_authorization_decisions,
                            WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA,
                            WEB_PUSH_DISPOSITION_REVOKED,
                        )
                        decisions = _resolve_owner_authorization_decisions(
                            {
                                WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA: [json.loads(row["authorization_json"] or "null")],
                            },
                            allow_sync_retry=False,
                        )
                        decision = decisions.get(row["owner_user_key"])
                        if decision is None or not decision.authorized:
                            if decision is not None and decision.disposition == WEB_PUSH_DISPOSITION_REVOKED:
                                stop_reason = "session_unavailable"
                            else:
                                return None
                        else:
                            context = decision.context
                    if stop_reason is None:
                        try:
                            store.authorize_session(conn, row["session_id"], authorization_context=context)
                        except LookupError:
                            stop_reason = "session_unavailable"
                if stop_reason is None:
                    if row["scope"] == "partner" and now >= row["expires_at"] - store.EXPIRY_END_LEAD_SECONDS:
                        ended = max(row["started_at"], now)
                        state = {
                            "turn_id": row["turn_id"],
                            "phase": "done",
                            "started_at": row["started_at"],
                            "ended_at": ended,
                            "confirmed_at": ended,
                            "partner": True,
                        }
                    else:
                        state = store.snapshot(
                            conn,
                            row["session_id"],
                            now,
                            pending,
                            row["turn_id"],
                            scope=row["scope"],
                            started_at=row["started_at"],
                            last_busy_at=row.get("last_busy_at"),
                            last_turn_id=row.get("last_turn_id"),
                            partner_mode="track",
                        )
                        if state is None:
                            stop_reason = "turn_unavailable"
                # For partner cards, when the partner is removed or the user's authority is
                # revoked/lowered, END the card immediately on the Lock Screen via push rather
                # than merely stopping updates — overriding even an unsent failed/stopped end
                # and its retry delay (temporary Agents keep stop-only semantics).
                forced_immediate_end = False
                if (
                    row["scope"] == "partner"
                    and stop_reason in ("session_unavailable", "turn_unavailable")
                    and subscription is not None
                ):
                    ended = max(row["started_at"], now)
                    state = {
                        "turn_id": row["turn_id"],
                        "phase": "done",
                        "started_at": row["started_at"],
                        "ended_at": ended,
                        "confirmed_at": ended,
                        "partner": True,
                    }
                    stop_reason = None
                    forced_immediate_end = True
                deliverable = None
                if stop_reason is None and subscription is not None:
                    deliverable = web_push_service.get_deliverable_by_endpoint(
                        conn, endpoint=subscription["endpoint"], user_key=row["owner_user_key"]
                    )
            finally:
                conn.rollback()

        def _should_replace(current_queued, current_last_phase) -> bool:
            if forced_immediate_end and (
                current_queued is None
                or current_queued.get("phase") != "done"
                or not current_queued.get("forced_end")
            ):
                return True
            return (
                (
                    current_queued is not None
                    and current_queued["ended_at"] is None
                    and (current_queued["phase"] != state["phase"] or state["ended_at"] is not None)
                )
                or (
                    current_queued is None
                    and (current_last_phase != state["phase"] or state["ended_at"] is not None)
                )
            )

        queued = json.loads(row["pending_state"]) if row["pending_state"] else None
        meta_changed = (
            stop_reason is None
            and not forced_immediate_end
            and row["scope"] == "partner"
            and state is not None
            and (
                state.get("last_busy_at") != row.get("last_busy_at")
                or state.get("last_turn_id") != row.get("last_turn_id")
            )
        )
        replace = False
        heartbeat_due = False
        if stop_reason is None:
            replace = _should_replace(queued, row["last_phase"])
            heartbeat_due = now - max(row["last_timestamp"], self._started_at) >= 900
            if (
                not meta_changed
                and not replace
                and not (queued is None and heartbeat_due)
                and (queued is None or now < row["retry_at"])
            ):
                return None

        # Step 2: short writer transaction only when a stop, tracking metadata, state update, or send stamp is owed.
        with self.engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            live_row = store.get(conn, activity_id)
            if live_row is None or live_row["status"] != "tracking":
                return None
            if stop_reason is not None:
                store.stop(conn, activity_id, stop_reason, now)
                return None
            if meta_changed:
                store.update(
                    conn,
                    activity_id,
                    last_busy_at=state.get("last_busy_at"),
                    last_turn_id=state.get("last_turn_id"),
                    updated_at=now,
                )
                live_row["last_busy_at"] = state.get("last_busy_at")
                live_row["last_turn_id"] = state.get("last_turn_id")
            queued = json.loads(live_row["pending_state"]) if live_row["pending_state"] else None
            replace = _should_replace(queued, live_row["last_phase"])
            heartbeat_due = now - max(live_row["last_timestamp"], self._started_at) >= 900
            if replace or (queued is None and heartbeat_due):
                queued = {**state, "priority": 10 if replace else 5}
                if forced_immediate_end:
                    queued["forced_end"] = True
                store.update(conn, activity_id, pending_state=json.dumps(queued), retry_count=0, retry_at=0)
                live_row["retry_at"] = 0
            if queued is None or now < live_row["retry_at"]:
                return None
            if deliverable is None:
                return None
            terminal = queued["ended_at"] is not None
            stamp = max(now, live_row["last_timestamp"] + 1)
            started_at = queued["started_at"]
            confirmed_at = max(now, started_at)
            body = {
                "activity_token": live_row["activity_token"],
                "event": "end" if terminal else "update",
                "timestamp": stamp,
                "priority": queued["priority"],
                "phase": queued["phase"],
                "started_at": started_at,
                "confirmed_at": confirmed_at,
            }
            if terminal:
                ended_at = max(started_at, queued["ended_at"])
                dismiss_at = (
                    ended_at
                    if live_row["scope"] == "partner" and queued["phase"] == "done"
                    else ended_at + 3600
                )
                body.update(ended_at=ended_at, dismiss_at=dismiss_at)
            else:
                body["stale_at"] = confirmed_at + 2400
                if queued["priority"] == 10 and queued["phase"] == "needsYou":
                    body["alert"] = "needsYou"
            store.update(conn, activity_id, last_timestamp=stamp, updated_at=now)
            return body, deliverable, decision

    @staticmethod
    def _current_send(conn, activity_id, body):
        # The controller lock does not cover UI/CLI retirement. Take the DB
        # writer lock only after relay IO, through the result commit.
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        row = store.get(conn, activity_id)
        if (row and row['status'] == 'tracking' and row['last_timestamp'] == body['timestamp']
                and row['activity_token'] == body['activity_token']):
            return row
        return None

    def _deliver(self, activity_id, subscription, body, decision):
        from core.web_push_notifications import delivery_held
        from storage.web_push_cutover import may_dispatch

        if not may_dispatch(self.engine, subscription) or delivery_held(decision):
            return
        now = int(self.clock())
        try:
            self.sender(subscription=subscription, body=body)
        except Exception as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            with self.engine.begin() as conn:
                row = self._current_send(conn, activity_id, body)
                if row is None:
                    return
                if status == 410:
                    try:
                        result = response.json()
                    except ValueError:
                        result = None
                    token_gone = isinstance(result, dict) and result.get("error") == "activity_token_gone"
                    store.stop(conn, activity_id, "token_gone" if token_gone else "registration_gone", now)
                elif status == 502 or (status is not None and 400 <= status < 500 and status != 429):
                    store.stop(conn, activity_id, "relay_rejected", now)
                else:
                    count = min(4, row["retry_count"] + 1)
                    # Unknown server/protocol failures retain the latest state too, but
                    # only the contracted transient errors get the three rapid retries.
                    rapid = status in {None, 429, 503} and count < 4
                    delay = retry_after(response, now) if rapid else max(900, retry_after(response, now))
                    store.update(conn, activity_id, retry_count=count, retry_at=now + delay, updated_at=now)
            # HTTP exception repr contains the registration URL. Do not log it or tokens.
            logger.warning("Live Activity delivery failed status=%s", status)
            return
        with self.engine.begin() as conn:
            if self._current_send(conn, activity_id, body) is None:
                return
            store.update(
                conn,
                activity_id,
                last_phase=body["phase"],
                confirmed_at=body["confirmed_at"],
                ended_at=body.get("ended_at"),
                status="ended" if body["event"] == "end" else "tracking",
                pending_state=None,
                retry_count=0,
                retry_at=0,
                updated_at=now,
            )


def retry_after(response, now: int) -> int:
    value = response.headers.get("retry-after", "") if response is not None else ""
    try:
        return max(1, int(value))
    except ValueError:
        try:
            return max(1, int(parsedate_to_datetime(value).timestamp()) - now)
        except (ValueError, TypeError, OverflowError):
            return 5


def controller_pending_question(controller, session_id: str) -> bool:
    """Read the controller's registered question handlers, never UI-process memory."""
    service = getattr(controller, "agent_service", None)
    for gate in getattr(service, "_turn_gates", {}).values():
        request = getattr(gate, "request", None)
        if request is None or not getattr(gate, "token", None):
            continue
        context = request.context
        payload = context.platform_specific or {}
        sid = payload.get("agent_session_id") or payload.get("workbench_session_id")
        if sid != session_id:
            continue
        agent = getattr(gate, "agent", None) or getattr(service, "agents", {}).get(gate.backend)
        handler = getattr(agent, "_question_handler", None)
        if handler is not None and handler.get_pending(request.base_session_id) is not None:
            return True
    return False


def controller_service(controller) -> LiveActivityService:
    service = getattr(controller, "live_activity_service", None)
    if service is None:
        service = LiveActivityService(pending_question=lambda sid: controller_pending_question(controller, sid))
        controller.live_activity_service = service
    return service
