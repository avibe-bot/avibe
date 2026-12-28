"""Local Surface v1 ingress. The Controller owns all link and socket state."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import ipaddress

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from starlette.responses import JSONResponse
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from core import surface_v1 as wire
from core.handlers.surfaces import NO_STORE, error_response, native_headers, refuse, request_object
from vibe import declared_proxy, internal_client
from vibe.direct_ingress import DIRECT_INGRESS_SCOPE_KEY


def _direct_loopback(connection) -> bool:
    from vibe.ui_server import _is_loopback_host, _websocket_peer_address

    peer = _websocket_peer_address(connection)
    return (connection.scope.get(DIRECT_INGRESS_SCOPE_KEY) is None
            and peer is not None and peer.is_loopback and _is_loopback_host(connection.headers.get("host"))
            and not any(name.startswith(("x-forwarded-", "cf-")) or name in {
                "forwarded", "true-client-ip", "x-real-ip", "x-original-forwarded-for",
            } for name in connection.headers))


def _local_native(connection) -> bool:
    from vibe.ui_server import _declared_proxy_admits, _is_private_address, _websocket_peer_address
    from vibe.network_position import position_snapshot

    if _direct_loopback(connection):
        return True
    if connection.scope.get(DIRECT_INGRESS_SCOPE_KEY) is not None:
        return False
    headers = connection.headers
    if any(name.startswith("cf-") or name in {"forwarded", "true-client-ip", "x-original-forwarded-for"}
           for name in headers):
        return False
    websocket = connection.scope["type"] == "websocket"
    origin = declared_proxy.forwarded_origin(headers, websocket=websocket)
    if not origin or not origin.startswith("https://") or origin != declared_proxy.normalize_origin("https://" + headers.get("host", "")):
        return False
    forwarded = headers.getlist("x-forwarded-for")
    if len(forwarded) != 1:
        return False
    try:
        client = ipaddress.ip_address(forwarded[0].strip())
    except ValueError:
        return False
    if not _is_private_address(client) or client.is_unspecified or client.is_multicast:
        return False
    config, _ = position_snapshot(recover=False)
    return _declared_proxy_admits(config, headers, _websocket_peer_address(connection),
                                 direct_ingress=False, websocket=websocket)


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
    from vibe import runtime

    routes = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    bridges = 0  # The serving UI has one event loop. Controller limits apply across both ingress paths.

    async def forward(request: Request):
        try:
            data = await request_object(request)
            status, result = await internal_client.surface_request(request.scope["path"].removeprefix(wire.PUBLIC_PREFIX), data)
            return JSONResponse(result, status_code=status, headers=NO_STORE)
        except wire.SurfaceError as error:
            return error_response(error)
        except internal_client.InternalServerUnavailable:
            return error_response(wire.SurfaceError("surface_transport_unavailable", 503))

    async def owner(request: Request):
        from vibe.ui_server import _request_authorization_context

        if not wire.canonical(request.scope, request.scope["path"]) or not _direct_loopback(request):
            return error_response(wire.SurfaceError("surface_owner_required", 403))

        async def handler():
            context = _request_authorization_context()
            if context is None or context.is_remote or not context.is_instance_owner:
                return error_response(wire.SurfaceError("surface_owner_required", 403))
            return await forward(request)

        return await app.dispatch_native_request(request, handler, parse_json=False)

    for path in ("/invitations", "/links/{surface_id}/rotation", "/links/{surface_id}/revoke"):
        routes.add_api_route(wire.VERSION + path, owner, methods=["POST"], include_in_schema=False)

    @routes.post(wire.VERSION + "/redeem")
    async def redeem(request: Request):
        if (not wire.canonical(request.scope, wire.PUBLIC_PREFIX + wire.VERSION + "/redeem")
                or not native_headers(request) or not await asyncio.to_thread(_local_native, request)):
            return error_response(wire.SurfaceError("surface_unauthorized", 403))
        if await asyncio.to_thread(runtime.database_migration_in_progress):
            return error_response(wire.SurfaceError("surface_registry_unavailable", 503))
        return await forward(request)

    @routes.websocket(wire.CONVERSATIONS)
    async def conversations(websocket: WebSocket):
        nonlocal bridges
        try:
            if (not wire.canonical(websocket.scope, wire.PUBLIC_PREFIX + wire.CONVERSATIONS)
                    or not native_headers(websocket) or not await asyncio.to_thread(_local_native, websocket)):
                raise wire.SurfaceError("surface_unauthorized", 403)
            credential = wire.bearer(websocket.headers.getlist("authorization"))
            if bridges >= wire.MAX_CONNECTIONS:
                raise wire.SurfaceError("connection_limit", 429)
        except wire.SurfaceError as error:
            return await refuse(websocket, error)

        bridges += 1
        accepted = False
        try:
            async with internal_client.surface_socket(credential) as control:
                await websocket.accept()
                accepted = True
                outcome = await _proxy_frames(websocket, control)
                if outcome is not None:
                    with suppress(WebSocketDisconnect, OSError, asyncio.TimeoutError):
                        await asyncio.wait_for(websocket.close(code=outcome[0], reason=outcome[1]), 2)
        except InvalidStatus as error:
            status = error.response.status_code
            code = {409: "surface_already_connected", 429: "connection_limit",
                    503: "surface_registry_unavailable"}.get(status, "surface_unauthorized")
            await refuse(websocket, wire.SurfaceError(code, status if status in {401, 403, 409, 429, 503} else 503))
        except (InvalidHandshake, OSError, asyncio.TimeoutError, internal_client.InternalServerUnavailable):
            if not accepted:
                await refuse(websocket, wire.SurfaceError("surface_transport_unavailable", 503))
        finally:
            bridges -= 1

    app.mount(wire.PUBLIC_PREFIX, routes)
