"""UI-server side relay: Controller inbox events → browser SSE broker.

The Controller process persists agent messages (``core.message_mirror``) and
publishes ``inbox.session.updated`` onto its in-process
``core.inbox_events.bus``, which ``core.internal_server`` exposes over the
dispatch Unix socket at ``GET /internal/events``. The UI server runs in a
*separate* process, so its ``vibe.sse_broker.broker`` never sees those events
directly. This module bridges the gap: one long-lived background task
subscribes to the controller feed and re-publishes every event to the local
broker, which fans it out to each browser's ``GET /api/events``.

One task per UI-server process (started from the ASGI ``startup`` hook). It
reconnects with backoff whenever the socket is missing (controller still
booting), the stream drops, or the controller restarts — so realtime inbox
updates self-heal without a UI reload.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque

from core import device_channel_release
from core.inbox_events import DEFINITIONS_UPDATED_EVENT, WORKBENCH_EVENTS_BRIDGE_STATUS_EVENT
from vibe import internal_client
from vibe.sse_broker import broker

logger = logging.getLogger(__name__)

# Reconnect backoff. The controller socket is often absent for a beat during
# co-startup / controller restart, so start tight (fast first connect) and cap
# it so a long-down controller doesn't busy-spin.
_BACKOFF_INITIAL = 1.0
_BACKOFF_MAX = 15.0
_bridge_connected = False
_LOCAL_EVENT_IDS_MAX = 256
_local_event_ids: set[str] = set()
_local_event_order: deque[str] = deque()
_local_event_lock = threading.Lock()


def remember_local_event(event_id: str) -> None:
    identity = str(event_id or "").strip()
    if not identity:
        return
    with _local_event_lock:
        if identity in _local_event_ids:
            return
        _local_event_ids.add(identity)
        _local_event_order.append(identity)
        while len(_local_event_order) > _LOCAL_EVENT_IDS_MAX:
            _local_event_ids.discard(_local_event_order.popleft())


def _consume_local_event(event_id: str) -> bool:
    identity = str(event_id or "").strip()
    if not identity:
        return False
    with _local_event_lock:
        if identity not in _local_event_ids:
            return False
        _local_event_ids.discard(identity)
        try:
            _local_event_order.remove(identity)
        except ValueError:
            pass
        return True


silent_folders: list[dict] = []


def is_bridge_connected() -> bool:
    return _bridge_connected


def _set_bridge_connected(connected: bool) -> None:
    global _bridge_connected
    if _bridge_connected == connected:
        return
    _bridge_connected = connected
    broker.publish(WORKBENCH_EVENTS_BRIDGE_STATUS_EVENT, {"connected": connected})


def publish_bot_update(handle, *, from_chat=False, moved=None) -> bool:
    """Only a handle (plus optional topic-list move) crosses processes. Derive chat invalidation from the current visible row."""
    from core.bots import is_valid_handle
    from storage.agent_session_rows import bot_route_row, bot_session_id_for_handle
    from storage.db import get_cached_sqlite_engine

    if not is_valid_handle(handle):
        return False
    row = None
    try:
        with get_cached_sqlite_engine(read_only=True).connect() as conn:
            row = bot_route_row(conn, bot_session_id_for_handle(conn, handle))
    except Exception:
        logger.debug("Bot session invalidation unavailable", exc_info=True)
    if from_chat and not row:
        return False
    broker.publish("bots.changed", {"handle": handle})
    if row:
        broker.publish("session.activity", dict(event="updated", session_id=row.id, scope_id=None,
                                                title=row.title, visibility=row.visibility, pinned=bool(row.pinned)))
    if isinstance(moved, dict) and isinstance(moved.get("session_id"), str) and moved["session_id"]:
        moved_payload = {"event": "moved", "session_id": moved["session_id"]}
        if "previous_project_id" in moved:
            moved_payload["previous_project_id"] = moved["previous_project_id"]
        if "project_id" in moved:
            moved_payload["project_id"] = moved["project_id"]
        if len(moved_payload) > 2:
            broker.publish("session.activity", moved_payload)
    return True


async def run_inbox_bridge() -> None:
    """Relay controller inbox events to the local SSE broker until cancelled.

    Never raises out (except ``CancelledError`` on shutdown): every failure
    path loops back into a reconnect so a transient controller outage can't
    kill the bridge.
    """

    backoff = _BACKOFF_INITIAL
    while True:
        try:
            async for event_type, data in internal_client.stream_events():
                # A flowing event proves the link is healthy → reset backoff so
                # the next genuine drop reconnects promptly.
                backoff = _BACKOFF_INITIAL
                if event_type == "connected":
                    # The internal feed's handshake, consumed here and not
                    # relayed. ``_set_bridge_connected`` already published the
                    # browser-facing expression of this exact fact, and the
                    # client turns that leg transition into one gap-ended
                    # signal. Forwarding this frame too made every controller
                    # recovery announce twice, because ``connected`` on the
                    # browser stream is a different claim -- "your subscription
                    # is established", carrying a sub_id and a heartbeat
                    # cadence this frame has never had. One fact, one owner,
                    # and the leg's owner is the side that tracks the leg.
                    snapshot = data.get('silent_folders', []) if isinstance(data, dict) else []
                    if silent_folders != snapshot:
                        silent_folders[:] = snapshot
                        broker.publish('folders.changed', {'silent_folders': snapshot})
                    _set_bridge_connected(True)
                    continue
                event_id = (
                    str(data.get("_event_id") or "")
                    if isinstance(data, dict)
                    else ""
                )
                if _consume_local_event(event_id):
                    continue
                if (device_channel_release.SHIPS_V1 and event_type == DEFINITIONS_UPDATED_EVENT
                        and data == {"definition_type": "device-channel"}):
                    from core import device_poll_wake
                    device_poll_wake.changed()
                if event_type == 'folders.changed':
                    silent_folders[:] = data['silent_folders']
                if event_type == "bots.changed":
                    if isinstance(data, dict) and data.get("order_only") is True:
                        from core.bots import is_valid_handle

                        handle = data.get("handle")
                        if is_valid_handle(handle):
                            broker.publish("bots.changed", {"handle": handle, "order_only": True})
                    else:
                        handle = data.get("handle") if isinstance(data, dict) else None
                        moved = data.get("moved") if isinstance(data, dict) else None
                        if isinstance(moved, dict):
                            await asyncio.to_thread(publish_bot_update, handle, moved=moved)
                        else:
                            await asyncio.to_thread(publish_bot_update, handle)
                    continue
                broker.publish(event_type, data)
        except asyncio.CancelledError:
            _set_bridge_connected(False)
            raise
        except internal_client.InternalServerUnavailable:
            logger.debug("inbox bridge: controller socket unavailable; retry in %.1fs", backoff)
        except Exception:
            logger.warning("inbox bridge: stream error; retry in %.1fs", backoff, exc_info=True)
        else:
            logger.debug("inbox bridge: controller feed closed; reconnect in %.1fs", backoff)
        _set_bridge_connected(False)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, _BACKOFF_MAX)
