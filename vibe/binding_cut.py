"""One in-memory gate for connections admitted through a pairing, including direct.

Only the scheduled revision reader publishes cuts. Never consult the issuer,
credential store or local state files from a connection's message path.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

import anyio

@dataclass(frozen=True)
class Cut:
    counter: int
    active: bool


# The reader owns pairing identity. The gate knows only whether the door is
# closed and whether it closed, even briefly, since a connection was admitted.
latest: Cut | None = None


def held() -> bool:
    cut = latest
    return cut is not None and cut.active


def publish(active: bool) -> Cut:
    """Called by the reader under the pairing lock. Never wait for teardown."""
    global latest
    previous = latest
    counter = previous.counter if previous else 0
    latest = cut = Cut(counter + int(active), active)
    if previous is None or previous.active != active:
        from vibe.direct_lifecycle import active_lifecycle
        owner = active_lifecycle()
        if owner is not None:
            owner.binding_changed(cut)
    return cut


async def serve(app, scope, receive, send):
    admitted = latest
    counter = admitted.counter if admitted else 0
    owner = asyncio.current_task()
    websocket = scope['type'] == 'websocket'
    started = None
    finished = False
    revoked = bool(admitted and admitted.active)
    closing = False

    def check():
        nonlocal revoked
        cut = latest
        if revoked or (cut and (cut.active or cut.counter != counter)):
            if not revoked:
                revoked = True
                if not closing and asyncio.current_task() is not owner:
                    owner.cancel()
            raise asyncio.CancelledError

    async def watch():
        while True:
            await asyncio.sleep(0.5)
            check()

    async def guarded_receive():
        check()
        message = await receive()
        check()
        return message

    async def guarded_send(message):
        nonlocal started, finished
        check()
        kind = message['type']
        if kind in ('http.response.start', 'websocket.accept', 'websocket.http.response.start'):
            started = kind
        if kind == 'websocket.close' or kind.endswith('response.body') and not message.get('more_body'):
            finished = True
        await send(message)

    watcher = None
    try:
        check()
        watcher = asyncio.create_task(watch())
        # A PTY may need several nonblocking writes for one admitted frame.
        if websocket:
            scope['vibe_check_binding'] = check
        await app(scope, guarded_receive, guarded_send)
    except asyncio.CancelledError:
        if not revoked:
            raise
        if hasattr(owner, 'uncancel'):
            owner.uncancel()
    finally:
        closing = True
        if watcher is not None:
            watcher.cancel()
            outer_cancel: asyncio.CancelledError | None = None
            # Shield watcher teardown from AnyIO cancel scopes and use asyncio.wait
            # rather than gather(..., return_exceptions=True): when the outer task is
            # cancelled before watcher finishes cancelling, _GatheringFuture replaces
            # the outer CancelledError(msg) with watcher's bare CancelledError(),
            # breaking AnyIO CancelScope matching and dropping the caller's reason.
            with anyio.CancelScope(shield=True):
                while not watcher.done():
                    try:
                        await asyncio.wait({watcher})
                    except asyncio.CancelledError as exc:
                        outer_cancel = exc
            if not watcher.cancelled():
                watcher.exception()
            if outer_cancel is not None:
                raise outer_cancel
    if revoked and not finished:
        if websocket and started != 'websocket.http.response.start':
            await send({'type': 'websocket.close', 'code': 1012})
        elif not started:
            await send({'type': 'http.response.start', 'status': 503, 'headers': [(b'cache-control', b'no-store')]})
            await send({'type': 'http.response.body', 'body': b''})
        # Never complete a truncated response. The server closes the transport.
