"""Public browser channel ingress backed by the controller's control socket."""
from __future__ import annotations

import asyncio
from dataclasses import asdict

import httpx
from anyio import CancelScope
from fastapi import Request, WebSocket, WebSocketDisconnect
from starlette.responses import JSONResponse

from core import device_channel_release
from core.browser_channel_contract import CHANNEL_PROTOCOL, TICKET_PREFIX, TICKET_TTL, Click
from core.mobile_health_contract import MobileError
from storage.device_channel_registry import TOKEN
from vibe import internal_client
from vibe.ui_device_channel_routes import NO_STORE, credential

TICKET_PATH = "/api/device/v1/browser/ticket"
SOCKET_PATH = "/api/device/v1/browser/connection"
TICKET_ROUTE = ("POST", TICKET_PATH)


def refuse_upgrade(scope) -> bool:
    # Apply this in the outer ASGI app, before host, policy, route or ticket checks.
    if scope["type"] != "websocket" or scope["path"] != SOCKET_PATH:
        return False
    # The extension channel is credential-free at the HTTP layer. In particular,
    # it must never either interpret or ignore a Web SID supplied during upgrade.
    return any(name.lower() in (b"authorization", b"cookie") for name, _ in scope["headers"])


def _ticket(websocket: WebSocket) -> str:
    if (websocket.scope.get("raw_path") != SOCKET_PATH.encode("ascii")
            or websocket.scope.get("query_string") or not device_channel_release.SHIPS_BROWSER_CONNECTION):
        raise MobileError("invalid_ticket", 401)
    protocols = websocket.scope.get("subprotocols", ())
    if len(protocols) != 2 or protocols[0] != CHANNEL_PROTOCOL or not protocols[1].startswith(TICKET_PREFIX):
        raise MobileError("invalid_ticket", 401)
    ticket = protocols[1][len(TICKET_PREFIX):]
    if not TOKEN.fullmatch(ticket):
        raise MobileError("invalid_ticket", 401)
    return ticket


async def _receive_clicks(websocket, connection_id, outgoing):
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        try:
            click = Click.from_frame(message.get("text") or "")
        except MobileError as error:
            result = {"type": "error", "code": error.code}
        else:
            values = {key: value for key, value in asdict(click).items() if value is not None}
            result = await internal_client.browser_channel_request("click", {"connection_id": connection_id, **values})
        await outgoing.put(result)


async def _receive_events(events, outgoing):
    async for frame in events:
        await outgoing.put(frame)


async def _send_frames(websocket, outgoing):
    while True:
        await websocket.send_json(await outgoing.get())


async def _exchange(websocket, events, connection_id):
    outgoing = asyncio.Queue(maxsize=16)
    tasks = (
        asyncio.create_task(_receive_clicks(websocket, connection_id, outgoing)),
        asyncio.create_task(_receive_events(events, outgoing)),
        asyncio.create_task(_send_frames(websocket, outgoing)),
    )
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if tasks[0] not in done:
            await websocket.close(code=1001)
    finally:
        for task in tasks:
            task.cancel()
        with CancelScope(shield=True):
            await asyncio.gather(*tasks, return_exceptions=True)


def register_browser_channel_routes(app):
    async def issue(request: Request):
        async def handler():
            from vibe.ui_server import device_listener_ticket

            try:
                if (not device_channel_release.SHIPS_BROWSER_CONNECTION
                        or device_channel_release.browser_account_channel_enabled()):
                    raise MobileError("not_found", 404)
                if request.url.scheme != "https":
                    raise MobileError("secure_transport_required", 403)
                if not await device_listener_ticket():
                    raise MobileError("device_channel_not_ready", 503)
                token = credential(request)
                result = await internal_client.browser_channel_request("ticket", {"credential": token})
                return JSONResponse({**result, "expires_in": TICKET_TTL}, headers=NO_STORE)
            except MobileError as error:
                return JSONResponse({"ok": False, "code": error.code}, status_code=error.status, headers=NO_STORE)
            except (internal_client.InternalServerUnavailable, httpx.TransportError):
                return JSONResponse({"ok": False, "code": "device_channel_not_ready"}, status_code=503, headers=NO_STORE)

        return await app.dispatch_native_request(request, handler, parse_json=False)

    async def connect(websocket: WebSocket):
        accepted = False
        try:
            ticket = _ticket(websocket)
            if websocket.url.scheme != "wss":
                raise MobileError("secure_transport_required", 403)
            events = internal_client.browser_channel_events(ticket)
            try:
                ready = await anext(events)
                if ready.get("type") != "ready":
                    raise MobileError("invalid_ticket", 401)
                connection_id = ready.pop("connection_id")
                await websocket.accept(subprotocol=CHANNEL_PROTOCOL)
                accepted = True
                await websocket.send_json(ready)
                await _exchange(websocket, events, connection_id)
            finally:
                with CancelScope(shield=True):
                    await events.aclose()
        except (WebSocketDisconnect, OSError):
            pass
        except (MobileError, StopAsyncIteration, internal_client.InternalServerUnavailable, httpx.TransportError):
            await websocket.close(code=1011 if accepted else 1008)

    app.add_api_route(TICKET_PATH, issue, methods=["POST"], include_in_schema=False)
    app.add_api_websocket_route(SOCKET_PATH, connect)
