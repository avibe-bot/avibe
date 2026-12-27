"""In-process pub/sub for workbench Server-Sent Events.

The workbench UI opens a long-lived ``GET /api/events`` request and the
handler subscribes here. The REST routes that mutate messages / sessions /
unread counts publish events back through ``broker.publish``; the broker fans
them out to every subscriber.

    The same SSE generators also feed WebSocket subscribers, so multiple
    documents do not exhaust the browser's HTTP/1.1 connection pool. Existing
    SSE clients keep their wire format and automatic browser reconnect.

Threading model:
    - Subscribers hold ``asyncio.Queue``; the SSE generator awaits them.
    - ``publish`` is safe to call from any thread (Flask-style sync
      routes, Agent worker threads, etc.) — it schedules
      ``call_soon_threadsafe`` on the event loop captured at first
      subscribe time. Sync callers don't need to know about the loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

SSE_BROKER_CLOSED_EVENT = "__avibe_sse_broker_closed__"


class _Subscription:
    """One subscriber's queue, plus what this broker failed to hand it.

    A bounded queue means "slow subscriber" and "lost events" are the same
    condition, and the loss is invisible from both ends: the publisher's
    ``put_nowait`` raised somewhere it cannot report, and the subscriber's socket
    stays perfectly healthy. Counting the discards here is what lets whoever owns
    that subscriber's stream tell it that its view has a hole in it.
    """

    __slots__ = ("queue", "dropped", "closed", "show_session", "user_key")

    def __init__(self, queue: asyncio.Queue, show_session: str | None = None, user_key: str | None = None) -> None:
        self.show_session = show_session
        self.user_key = user_key
        self.queue = queue
        self.dropped = 0
        self.closed = False


class SSEBroker:
    def __init__(self) -> None:
        self._subscribers: dict[int, _Subscription] = {}
        self._general: set[int] = set()
        self._show: dict[str, set[int]] = {}
        self._next_id = 0
        # Best-effort device telemetry; never limit actual subscriptions.
        self._tunnels: dict[int, tuple[str, str, str]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False
        # ``subscribe`` / ``unsubscribe`` run on the event loop thread while
        # ``publish`` runs from any thread (sync REST routes, IM threads).
        # Plain ``list(dict.values())`` mid-mutation can raise
        # ``RuntimeError: dictionary changed size during iteration``, so we
        # guard the read with a short-held lock.
        self._lock = threading.Lock()

    def subscribe(self, *, user_key: str | None = None) -> tuple[int, asyncio.Queue]:
        """Register a new subscriber. Must be called from an event-loop coroutine."""

        return self._subscribe(None, user_key=user_key)

    def subscribe_show(self, session_id: str) -> tuple[int, asyncio.Queue]:
        """Route only this page's data, plus authorization and shutdown wakeups."""
        if not session_id:
            raise ValueError("missing Show session")
        return self._subscribe(session_id)

    def subscribe_authorization(self) -> tuple[int, asyncio.Queue]:
        """HMR monitors receive control signals but never page or Workbench data."""
        return self._subscribe("")

    def _subscribe(self, session_id: str | None, *, user_key: str | None = None) -> tuple[int, asyncio.Queue]:
        self._loop = asyncio.get_event_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        with self._lock:
            sub_id = self._next_id
            self._next_id += 1
            if self._closed:
                subscription = _Subscription(queue, user_key=user_key)
                subscription.closed = True
                queue.put_nowait((SSE_BROKER_CLOSED_EVENT, ""))
                total = len(self._subscribers)
            else:
                self._subscribers[sub_id] = _Subscription(queue, session_id, user_key=user_key)
                bucket = self._general if session_id is None else self._show.setdefault(session_id, set())
                bucket.add(sub_id)
                total = len(self._subscribers)
        logger.debug("SSE subscriber %s connected (total=%s)", sub_id, total)
        return sub_id, queue

    def mark_remote_tunnel(self, sub_id: int, binding: str, subject: str, sid: str) -> None:
        with self._lock:
            if not self._closed and sub_id in self._subscribers and len(self._tunnels) < 256:
                self._tunnels[sub_id] = (binding, subject, sid)

    def tunnel_sessions(self, binding: str) -> set[tuple[str, str]]:
        with self._lock:
            if self._closed:
                return set()
            return {(sub, sid) for paired, sub, sid in self._tunnels.values() if paired == binding}

    def unsubscribe(self, sub_id: int) -> None:
        with self._lock:
            self._tunnels.pop(sub_id, None)
            removed = self._subscribers.pop(sub_id, None)
            if removed is not None:
                removed.closed = True
                key = removed.show_session
                if key is None:
                    self._general.discard(sub_id)
                else:
                    self._show[key].discard(sub_id)
                    if not self._show[key]:
                        del self._show[key]
            total = len(self._subscribers)
        if removed:
            logger.debug("SSE subscriber %s disconnected (total=%s)", sub_id, total)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def dropped_count(self, sub_id: int) -> int:
        """How many events this broker discarded for one subscriber, ever.

        Monotonic for the life of the subscription, so a caller compares it
        against its own last reading rather than resetting it: two readers of the
        same subscription must not be able to consume each other's evidence.
        Returns 0 for an unknown ``sub_id`` -- a subscription that no longer
        exists has no continuity left to speak for.
        """

        with self._lock:
            subscription = self._subscribers.get(sub_id)
        return subscription.dropped if subscription is not None else 0

    def close_all(self) -> None:
        """Wake every subscriber and reject late subscribers during shutdown.

        This is called from Uvicorn's signal handler. Do not acquire ``_lock``
        here: a signal can interrupt an event-loop operation while it holds the
        lock, so closure must be recorded and scheduled without waiting.
        """

        self._closed = True
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._close_all_now)
        except RuntimeError:
            return

    def _close_all_now(self) -> None:
        with self._lock:
            subscriptions = list(self._subscribers.values())
        for subscription in subscriptions:
            if subscription.closed:
                continue
            subscription.closed = True
            while subscription.queue.full():
                try:
                    subscription.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            try:
                subscription.queue.put_nowait((SSE_BROKER_CLOSED_EVENT, ""))
            except asyncio.QueueFull:
                subscription.dropped += 1
                logger.debug("SSE subscriber close signal could not be queued")

    def publish(self, event_type: str, data: Any) -> None:
        """Fan a JSON event out to every subscriber.

        Safe from any thread. No-op when there are no subscribers (the
        common case during boot / headless setups).
        """

        loop = self._loop
        if loop is None:
            return
        only_user_key = data.get("only_user_key") if isinstance(data, dict) else None
        if not isinstance(only_user_key, str) or not only_user_key:
            only_user_key = None
        wire_data = (
            {k: v for k, v in data.items() if k != "only_user_key"}
            if only_user_key is not None and isinstance(data, dict)
            else data
        )
        # Snapshot under the lock so a concurrent subscribe/unsubscribe on
        # the event loop thread cannot mutate the dict mid-iteration.
        with self._lock:
            if self._closed:
                return
            if event_type in {"authorization.changed", "authorization.session-revoked"}:
                subscriptions = list(self._subscribers.values())
            else:
                ids = self._general
                if event_type in {"show.event", "show.dispatch"} and isinstance(wire_data, dict):
                    session_id = wire_data.get("session_id")
                    if isinstance(session_id, str) and session_id and session_id in self._show:
                        ids = ids | self._show[session_id]
                subscriptions = [self._subscribers[key] for key in ids]
            if only_user_key is not None:
                subscriptions = [sub for sub in subscriptions if sub.user_key == only_user_key]
        if not subscriptions:
            return
        payload = json.dumps({"type": event_type, "data": wire_data}, sort_keys=True, separators=(",", ":"))
        for subscription in subscriptions:
            try:
                loop.call_soon_threadsafe(self._put_nowait, subscription, event_type, payload)
            except RuntimeError:
                # Loop was closed; skip silently — next subscribe will
                # capture a fresh loop.
                pass

    @staticmethod
    def _put_nowait(subscription: _Subscription, event_type: str, payload: str) -> None:
        """Hand one event to one subscriber, and record it if that fails.

        Every path here that does not enqueue is a lost event and must count as
        one: the subscriber has no other way to find out, and a discard nobody
        counted is a hole in its view that reads exactly like quiet. Runs on the
        event loop thread via ``call_soon_threadsafe``, same as the generator
        that reads the count, so the counter needs no lock of its own.
        """

        if subscription.closed:
            return
        try:
            subscription.queue.put_nowait((event_type, payload))
        except asyncio.QueueFull:
            subscription.dropped += 1
            logger.warning("SSE subscriber queue full; dropping %s event", event_type)


# Module-level singleton — ui_server.py imports this and Avibe / REST
# routes call ``broker.publish`` from their write paths.
broker = SSEBroker()
