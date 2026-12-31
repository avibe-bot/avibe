"""Local Surface v1 ingress. The Controller owns all link and socket state."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json

from fastapi import WebSocket, WebSocketDisconnect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from core import surface_peer_policy, surface_v1 as wire
from core.surface_http import native_headers, refuse
from vibe import local_origin
from vibe.direct_ingress import DIRECT_INGRESS_SCOPE_KEY


def _direct_loopback(connection) -> bool:
    from vibe.ui_server import _is_loopback_host, _websocket_peer_address

    peer = _websocket_peer_address(connection)
    return (connection.scope.get(DIRECT_INGRESS_SCOPE_KEY) is None
            and peer is not None and peer.is_loopback and _is_loopback_host(connection.headers.get("host"))
            and not any(name.startswith(("x-forwarded-", "cf-")) or name in {
                "forwarded", "true-client-ip", "x-real-ip", "x-original-forwarded-for",
            } for name in connection.headers))


def is_surface_websocket(scope) -> bool:
    return scope["type"] == "websocket" and scope["path"] == wire.LOOPBACK_CONVERSATIONS


async def refuse_nonlocal_surface(scope, receive, send) -> bool:
    """Apply the Surface fence before any generic network or upgrade handling."""
    if not is_surface_websocket(scope):
        return False
    websocket = WebSocket(scope, receive, send)
    if (wire.canonical(scope, wire.LOOPBACK_CONVERSATIONS) and native_headers(websocket)
            and _direct_loopback(websocket) and await local_origin.check(scope)):
        return False
    await refuse(websocket, wire.SurfaceError("surface_unauthorized", 403))
    return True


async def _proxy_frames(websocket: WebSocket, control) -> tuple[int, str] | None:
    async def upload():
        while True:
            frame = await websocket.receive()
            if frame["type"] == "websocket.disconnect":
                return None
            data = frame["text"] if frame.get("text") is not None else frame["bytes"]
            if len(data) > wire.MAX_FRAME_BYTES or (isinstance(data, str) and len(data.encode("utf-8")) > wire.MAX_FRAME_BYTES):
                return 1009, "frame_too_large"
            await control.send(data)

    async def download():
        while True:
            frame = await control.recv()
            await asyncio.wait_for(websocket.send_text(frame), 2)

    tasks = [asyncio.create_task(upload()), asyncio.create_task(download())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        # Prefer a client disconnect or a local oversize refusal if both directions completed.
        task = tasks[0] if tasks[0] in done else tasks[1]
        return task.result()
    except ConnectionClosed as closed:
        if closed.rcvd is not None:
            return closed.rcvd.code, closed.rcvd.reason
        return 1011, "surface_transport_unavailable"
    except (WebSocketDisconnect, OSError):
        return None
    except asyncio.TimeoutError:
        return 1008, "connection_timeout"
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def register_surface_routes(app) -> None:
    @app.websocket(wire.LOOPBACK_CONVERSATIONS)
    async def conversations(websocket: WebSocket):
        from vibe import internal_client

        accepted = False
        try:
            await surface_peer_policy.require_loopback_peer(websocket)
            credential = wire.bearer(websocket.headers.getlist("authorization"))
            async with internal_client.surface_socket(credential) as control:
                await websocket.accept()
                accepted = True
                outcome = await _proxy_frames(websocket, control)
                if outcome is not None:
                    with suppress(WebSocketDisconnect, OSError, asyncio.TimeoutError):
                        await asyncio.wait_for(websocket.close(code=outcome[0], reason=outcome[1]), 2)
        except wire.SurfaceError as error:
            await refuse(websocket, error)
        except InvalidStatus as error:
            status = error.response.status_code
            code = {409: "surface_already_connected", 429: "connection_limit",
                    503: "surface_registry_unavailable"}.get(status, "surface_unauthorized")
            if status == 429:
                with suppress(ValueError):
                    if json.loads(error.response.body or b"") == {"code": "surface_busy"}:
                        code = "surface_busy"
            await refuse(websocket, wire.SurfaceError(code, status if status in {401, 403, 409, 429, 503} else 503))
        except (InvalidHandshake, OSError, asyncio.TimeoutError, internal_client.InternalServerUnavailable):
            if not accepted:
                await refuse(websocket, wire.SurfaceError("surface_transport_unavailable", 503))
