from __future__ import annotations

import asyncio

import pytest


def test_inbox_bridge_publishes_controller_bridge_status(monkeypatch):
    from vibe import inbox_bridge

    published = []
    inbox_bridge._bridge_connected = False

    async def stream_events():
        yield "connected", {}
        yield "runs.updated", {"run_id": "run_1", "status": "queued"}

    async def stop_after_disconnect(_delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(inbox_bridge.internal_client, "stream_events", stream_events)
    monkeypatch.setattr(inbox_bridge.broker, "publish", lambda event_type, data: published.append((event_type, data)))
    monkeypatch.setattr(inbox_bridge.asyncio, "sleep", stop_after_disconnect)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(inbox_bridge.run_inbox_bridge())

    assert inbox_bridge.is_bridge_connected() is False
    # The internal feed's own handshake is consumed, not relayed: the status
    # frame beside it is the browser-facing expression of the same fact, and one
    # fact announced twice made every controller recovery cost two catch-ups.
    assert published == [
        ("workbench.events.bridge.status", {"connected": True}),
        ("runs.updated", {"run_id": "run_1", "status": "queued"}),
        ("workbench.events.bridge.status", {"connected": False}),
    ]


def test_inbox_bridge_tracks_current_status(monkeypatch):
    from vibe import inbox_bridge

    published = []
    inbox_bridge._bridge_connected = False
    monkeypatch.setattr(inbox_bridge.broker, "publish", lambda event_type, data: published.append((event_type, data)))

    inbox_bridge._set_bridge_connected(True)
    assert inbox_bridge.is_bridge_connected() is True

    inbox_bridge._set_bridge_connected(True)
    inbox_bridge._set_bridge_connected(False)

    assert inbox_bridge.is_bridge_connected() is False
    assert published == [
        ("workbench.events.bridge.status", {"connected": True}),
        ("workbench.events.bridge.status", {"connected": False}),
    ]


def test_hfr_173_local_event_echo_is_suppressed_once(monkeypatch):
    """HFR-173: local event fanout and bounded bridge echo dedupe deliver once."""

    from vibe import inbox_bridge

    published = []
    inbox_bridge._bridge_connected = False
    inbox_bridge._local_event_ids.clear()
    inbox_bridge._local_event_order.clear()
    inbox_bridge.remember_local_event("event-1")

    async def stream_events():
        yield "vaults.updated", {"_event_id": "event-1", "scope": "request"}
        yield "vaults.updated", {"_event_id": "event-1", "scope": "request"}

    async def stop_after_disconnect(_delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(inbox_bridge.internal_client, "stream_events", stream_events)
    monkeypatch.setattr(
        inbox_bridge.broker,
        "publish",
        lambda event_type, data: published.append((event_type, data)),
    )
    monkeypatch.setattr(inbox_bridge.asyncio, "sleep", stop_after_disconnect)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(inbox_bridge.run_inbox_bridge())

    assert published == [
        ("vaults.updated", {"_event_id": "event-1", "scope": "request"}),
    ]


def test_hfr_173_local_event_dedupe_is_bounded():
    from vibe import inbox_bridge

    inbox_bridge._local_event_ids.clear()
    inbox_bridge._local_event_order.clear()
    for index in range(inbox_bridge._LOCAL_EVENT_IDS_MAX + 3):
        inbox_bridge.remember_local_event(f"event-{index}")

    assert len(inbox_bridge._local_event_ids) == inbox_bridge._LOCAL_EVENT_IDS_MAX
    assert "event-0" not in inbox_bridge._local_event_ids
    assert f"event-{inbox_bridge._LOCAL_EVENT_IDS_MAX + 2}" in inbox_bridge._local_event_ids


def test_order_only_bots_changed_skips_session_activity_invalidation(monkeypatch):
    """Recency-only ``bots.changed`` relays the reorder signal without emitting a route-less session update."""
    from vibe import inbox_bridge

    published = []
    route_updates = []
    inbox_bridge._bridge_connected = False
    inbox_bridge._local_event_ids.clear()
    inbox_bridge._local_event_order.clear()

    async def stream_events():
        yield "bots.changed", {"handle": "observer", "order_only": True}
        yield "bots.changed", {"handle": "observer"}

    async def stop_after_disconnect(_delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(inbox_bridge.internal_client, "stream_events", stream_events)
    monkeypatch.setattr(
        inbox_bridge.broker,
        "publish",
        lambda event_type, data: published.append((event_type, data)),
    )
    monkeypatch.setattr(
        inbox_bridge,
        "publish_bot_update",
        lambda handle: route_updates.append(handle),
    )
    monkeypatch.setattr(inbox_bridge.asyncio, "sleep", stop_after_disconnect)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(inbox_bridge.run_inbox_bridge())

    assert published == [("bots.changed", {"handle": "observer", "order_only": True})]
    assert route_updates == ["observer"]


def test_local_publish_bots_changed_order_only_skips_publish_bot_update(monkeypatch):
    """Non-controller ``publish_bots_changed(..., order_only=True)`` skips route-clearing ``publish_bot_update``."""
    from core import inbox_events
    from vibe import inbox_bridge, internal_client
    from vibe.sse_broker import broker

    published = []
    route_updates = []
    relayed = []
    monkeypatch.setattr(inbox_events, "is_controller_process", lambda: False)
    monkeypatch.setattr(broker, "publish", lambda event_type, data: published.append((event_type, data)))
    monkeypatch.setattr(inbox_bridge, "publish_bot_update", lambda handle: route_updates.append(handle))
    monkeypatch.setattr(
        internal_client,
        "publish_event_sync",
        lambda topic, payload, timeout=1.5: relayed.append((topic, payload)),
    )

    inbox_events.publish_bots_changed("observer", order_only=True)

    assert published == [("bots.changed", {"handle": "observer", "order_only": True})]
    assert route_updates == []
    assert len(relayed) == 1 and relayed[0][0] == "bots.changed" and relayed[0][1]["order_only"] is True
