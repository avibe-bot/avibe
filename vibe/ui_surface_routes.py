"""Local Surface v1 ingress. The Controller owns all link and socket state."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, suppress
import ipaddress
import json

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from starlette.responses import JSONResponse
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from core import surface_v1 as wire
from core.handlers.surfaces import NO_STORE, PreAuthBudget, error_response, native_headers, refuse, request_object
from vibe import declared_proxy, internal_client
from vibe.direct_ingress import DIRECT_INGRESS_SCOPE_KEY

_RELEASE_PREAUTH = "avibe_surface_release_preauth"


class SurfacePreAuthMiddleware:
    """Bound native admission before the UI's shared network and migration checks."""

    def __init__(self, app):
        self.app = app
        self.budget = PreAuthBudget()

    async def __call__(self, scope, receive, send):
        path = scope.get("path")
        websocket = scope["type"] == "websocket" and path == wire.PUBLIC_PREFIX + wire.CONVERSATIONS
        redeem = (scope["type"] == "http" and scope["method"] == "POST"
                  and path == wire.PUBLIC_PREFIX + wire.VERSION + "/redeem")
        if not (websocket or redeem):
            return await self.app(scope, receive, send)
        with ExitStack() as attempt:
            try:
                attempt.enter_context(self.budget.claim())
            except wire.SurfaceError as error:
                if websocket:
                    return await refuse(WebSocket(scope, receive, send), error)
                return await error_response(error)(scope, receive, send)
            if websocket:
                scope = {**scope, _RELEASE_PREAUTH: attempt.close}
            return await self.app(scope, receive, send)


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

    @routes.post(wire.VERSION + "/redeem")
    async def redeem(request: Request):
        try:
            if not wire.canonical(request.scope, wire.PUBLIC_PREFIX + wire.VERSION + "/redeem") or not native_headers(request):
                raise wire.SurfaceError("surface_unauthorized", 403)
            if not await asyncio.to_thread(_local_native, request):
                raise wire.SurfaceError("surface_unauthorized", 403)
            if await asyncio.to_thread(runtime.database_migration_in_progress):
                raise wire.SurfaceError("surface_registry_unavailable", 503)
            data = await request_object(request)
            status, result = await internal_client.surface_request(wire.VERSION + "/redeem", data)
            return JSONResponse(result, status_code=status, headers=NO_STORE)
        except wire.SurfaceError as error:
            return error_response(error)
        except internal_client.InternalServerUnavailable:
            return error_response(wire.SurfaceError("surface_transport_unavailable", 503))

    @routes.websocket(wire.CONVERSATIONS)
    async def conversations(websocket: WebSocket):
        accepted = False
        try:
            if not wire.canonical(websocket.scope, wire.PUBLIC_PREFIX + wire.CONVERSATIONS) or not native_headers(websocket):
                raise wire.SurfaceError("surface_unauthorized", 403)
            credential = wire.bearer(websocket.headers.getlist("authorization"))
            if not await asyncio.to_thread(_local_native, websocket):
                raise wire.SurfaceError("surface_unauthorized", 403)
            async with internal_client.surface_socket(credential) as control:
                websocket.scope[_RELEASE_PREAUTH]()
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

    app.mount(wire.PUBLIC_PREFIX, routes)
