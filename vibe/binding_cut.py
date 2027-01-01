"""One in-memory gate for connections admitted through a pairing, including direct.

Only the scheduled revision reader publishes cuts. Never consult the issuer,
credential store or local state files from a connection's message path.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from vibe.account_session_revoke import pairing_epoch_for_identity


def identity(config) -> str | None:
    """Identify an already admitted snapshot without opening sealed credentials."""
    try:
        cloud = config.remote_access.vibe_cloud
        generation = cloud.instance_secret_generation
        if generation:
            return pairing_epoch_for_identity(cloud.backend_url, cloud.instance_id,
                                              [cloud.instance_secret_ref, generation])
        return pairing_epoch_for_identity(cloud.backend_url, cloud.instance_id, cloud.instance_secret)
    except (AttributeError, TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Cut:
    binding: str
    token: str
    active: bool


# Immutable snapshots: a connection that missed a brief cut must still end.
latest: Cut | None = None


def held(config) -> bool:
    cut = latest
    return bool(cut and cut.active and cut.binding and cut.binding == identity(config))


def publish(cut: Cut) -> None:
    """Called by the polling thread under the pairing lock. Never wait for teardown."""
    global latest
    previous, latest = latest, cut
    if previous is None or (previous.binding, previous.active) != (cut.binding, cut.active):
        from vibe.direct_lifecycle import active_lifecycle
        owner = active_lifecycle()
        if owner is not None:
            owner.binding_changed(cut)


async def serve(app, scope, receive, send, config):
    binding = identity(config)
    if binding is None:
        await app(scope, receive, send)
        return
    admitted = latest
    owner = asyncio.current_task()
    websocket = scope['type'] == 'websocket'
    started = None
    finished = revoked = False

    def check():
        nonlocal revoked
        cut = latest
        # Whatever came in before the word ends by it, under whatever name: moving the keys into the sealed
        # store renames this same pairing while its connections stay open.
        # An old word cannot close a new pairing: it is published only under the config lock
        # while the same pairing is still current.
        newer = cut is not admitted
        if revoked or (cut and (cut.active and newer or cut.binding == binding and (cut.active or newer))):
            if not revoked:
                revoked = True
                if asyncio.current_task() is not owner:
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
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
    if revoked and not finished:
        if websocket and started != 'websocket.http.response.start':
            await send({'type': 'websocket.close', 'code': 1012})
        elif not started:
            await send({'type': 'http.response.start', 'status': 503, 'headers': [(b'cache-control', b'no-store')]})
            await send({'type': 'http.response.body', 'body': b''})
        # Never complete a truncated response. The server closes the transport.
