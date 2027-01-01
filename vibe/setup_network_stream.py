"""End an anonymous setup-network stream when its persisted authority ends."""

from __future__ import annotations

import asyncio

import anyio

from vibe.network_position import position_snapshot

CHECK_INTERVAL_SECONDS = 1.0


async def serve_setup_connection(app, scope, receive, send, still_admitted):
    """Ordinary finite HTTP responses need no watcher. WS and SSE outlive admission."""
    owner = asyncio.current_task()
    websocket = scope["type"] == "websocket"
    streaming = False
    revoked = False
    closing = False
    started = False
    finished = False
    monitor = None

    def lease_valid():
        try:
            config, state = position_snapshot()
            return still_admitted(config, state)
        except Exception:
            # A failed admission read must close the lease, not just its watcher.
            return False

    async def check():
        nonlocal revoked
        if revoked or not await asyncio.to_thread(lease_valid):
            if not revoked:
                revoked = True
                if not closing and asyncio.current_task() is not owner:
                    owner.cancel()
            # A send/receive pump may be a child of the handler. Never hand it
            # one more frame while cancellation travels through the task tree.
            raise asyncio.CancelledError

    async def watch():
        while True:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            await check()

    async def protected_receive():
        message = await receive()
        if message["type"] == "websocket.receive":
            await check()
        return message

    async def protected_send(message):
        nonlocal streaming, started, finished, monitor
        kind = message["type"]
        if kind == "http.response.start":
            streaming = any(
                k == b"content-type" and v.lower().split(b";", 1)[0] == b"text/event-stream"
                for k, v in message.get("headers", ())
            )
        if websocket and kind in ("websocket.accept", "websocket.send") or streaming:
            await check()
            if monitor is None:
                monitor = asyncio.create_task(watch())
        await send(message)
        if kind in ("http.response.start", "websocket.accept"):
            started = True
        if kind == "websocket.close" or kind == "http.response.body" and not message.get("more_body"):
            finished = True

    try:
        await app(scope, protected_receive, protected_send)
    except asyncio.CancelledError:
        if not revoked:
            raise
        # This cancellation belongs to the lease. Keep incidental server or
        # peer cancellations untouched.
        uncancel = getattr(owner, "uncancel", None)
        if uncancel is not None:
            uncancel()
    finally:
        closing = True
        if monitor is not None:
            monitor.cancel()
            outer_cancel: asyncio.CancelledError | None = None
            # Shield monitor teardown from AnyIO cancel scopes and use asyncio.wait
            # rather than gather(..., return_exceptions=True): when the outer task is
            # cancelled before monitor finishes cancelling, _GatheringFuture replaces
            # the outer CancelledError(msg) with monitor's bare CancelledError(),
            # breaking AnyIO CancelScope matching and dropping the caller's reason.
            with anyio.CancelScope(shield=True):
                while not monitor.done():
                    try:
                        await asyncio.wait({monitor})
                    except asyncio.CancelledError as exc:
                        outer_cancel = exc
            if not monitor.cancelled():
                monitor.exception()
            if outer_cancel is not None:
                raise outer_cancel
    if revoked and not finished:
        if websocket:
            await send({"type": "websocket.close", "code": 1008})
        else:
            if not started:
                await send({"type": "http.response.start", "status": 503, "headers": [(b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": b""})
