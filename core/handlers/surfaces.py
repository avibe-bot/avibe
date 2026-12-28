"""Controller-owned Surface enrollment and connection lifecycle."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from uuid import uuid4

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from core import surface_v1 as wire
from core.surface_http import NO_STORE, error_response, native_headers, refuse
from storage import device_surface_registry as registry

FENCE_INTERVAL = 5
ACTIVITY_WRITE_INTERVAL = 60
SEND_TIMEOUT = 2
MAX_GATE_OPERATIONS = 8


async def request_object(request: Request) -> dict:
    if request.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
        raise wire.SurfaceError("invalid_payload")
    data = bytearray()
    try:
        async for chunk in request.stream():
            if len(data) + len(chunk) > wire.MAX_FRAME_BYTES:
                raise wire.SurfaceError("frame_too_large", 413)
            data.extend(chunk)
    except ClientDisconnect:
        raise wire.SurfaceError("request_closed", 400) from None
    return wire.parse_object(data)


def _digest(data) -> str:
    value = data.get("credential_digest")
    if not isinstance(value, str) or not wire.HEX_DIGEST.fullmatch(value):
        raise wire.SurfaceError("invalid_payload")
    return value


@dataclass(eq=False)
class Connection:
    link: registry.Link
    id: str = field(default_factory=lambda: "sc_" + uuid4().hex)
    ended: asyncio.Event = field(default_factory=asyncio.Event)

    def ready(self, display_name: str) -> dict:
        return {"type": "surface.ready", "surface_id": self.link.surface_id, "connection_id": self.id,
                "target": {**wire.target(self.link.bot), "display_name": display_name}, "manifest": self.link.manifest,
                "context_policy": wire.CONTEXT_POLICY, "limits": {
                    "max_frame_bytes": wire.MAX_FRAME_BYTES,
                    "heartbeat_timeout_seconds": wire.HEARTBEAT_TIMEOUT,
                    "heartbeat_min_interval_ms": wire.HEARTBEAT_MIN_INTERVAL_MS,
                    "max_connections_per_surface": 1,
                }}


class SurfaceService:
    def __init__(self, dispatch=None) -> None:
        self._dispatch = dispatch
        self._gate = asyncio.Lock()
        self._gate_operations = 0
        self._connections: dict[str, Connection] = {}

    @asynccontextmanager
    async def _serialized(self):
        if self._gate_operations >= MAX_GATE_OPERATIONS:
            raise wire.SurfaceError("surface_busy", 429)
        self._gate_operations += 1
        try:
            async with self._gate:
                yield
        finally:
            self._gate_operations -= 1

    def _end(self, surface_id: str) -> None:
        connection = self._connections.pop(surface_id, None)
        if connection is not None:
            connection.ended.set()

    async def invite(self, data: dict) -> dict:
        from core.bots import is_valid_handle
        from core.mobile_health_contract import MobileError, text

        wire.fields(data, {"credential_digest", "kind", "display_name"}, {"bot"})
        kind, bot = data["kind"], data.get("bot", "main")
        if not isinstance(kind, str) or kind not in wire.KINDS or not is_valid_handle(bot):
            raise wire.SurfaceError("invalid_payload")
        try:
            display_name = text(data["display_name"], limit=120)
        except MobileError:
            raise wire.SurfaceError("invalid_payload") from None
        return await asyncio.to_thread(registry.issue, kind, display_name, bot, _digest(data))

    async def rotate(self, surface_id: str, data: dict) -> dict:
        wire.fields(data, {"credential_digest"})
        return await asyncio.to_thread(registry.issue_rotation, surface_id, _digest(data))

    async def redeem(self, code_digest: str, digest: str) -> dict:
        async with self._serialized():
            link = await asyncio.to_thread(registry.redeem, code_digest, digest)
            self._end(link.surface_id)
            return link.public()

    async def revoke(self, surface_id: str, data: dict) -> dict:
        wire.fields(data, set())
        # The Owner can fence a link while the ordinary operation queue is full.
        async with self._gate:
            result = await asyncio.to_thread(registry.revoke, surface_id)
            self._end(surface_id)
            return result

    async def _admit(self, link: registry.Link) -> Connection:
        async with self._serialized():
            # A verified credential can be rotated or revoked while waiting.
            await asyncio.to_thread(registry.check, link)
            if len(self._connections) >= wire.MAX_CONNECTIONS:
                raise wire.SurfaceError("connection_limit", 429)
            if link.surface_id in self._connections:
                raise wire.SurfaceError("surface_already_connected", 409)
            connection = Connection(link)
            self._connections[link.surface_id] = connection
            return connection

    async def serve(self, websocket: WebSocket, link: registry.Link) -> None:
        try:
            connection = await self._admit(link)
        except wire.SurfaceError as error:
            return await refuse(websocket, error)
        code, reason = 1000, ""
        try:
            await websocket.accept()
            await self._converse(websocket, connection)
        except (WebSocketDisconnect, OSError):
            return
        except wire.SurfaceError as error:
            code, reason = {413: 1009, 503: 1013}.get(error.status, 1008), error.code
        except asyncio.TimeoutError:
            code, reason = 1008, "connection_timeout"
        finally:
            if self._connections.get(connection.link.surface_id) is connection:
                del self._connections[connection.link.surface_id]
        with suppress(WebSocketDisconnect, OSError, asyncio.TimeoutError):
            await asyncio.wait_for(websocket.close(code=code, reason=reason), SEND_TIMEOUT)

    async def _converse(self, websocket: WebSocket, connection: Connection) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wire.OPEN_TIMEOUT
        last_heartbeat = None
        last_touch = None
        text = None
        ended = asyncio.create_task(connection.ended.wait())
        incoming = asyncio.create_task(websocket.receive())
        try:
            while True:
                wait = min(FENCE_INTERVAL, max(0, deadline - loop.time()))
                done, _ = await asyncio.wait({incoming, ended}, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                if ended in done:
                    raise wire.SurfaceError("surface_unauthorized", 401)
                if loop.time() >= deadline:
                    raise wire.SurfaceError("open_timeout" if last_touch is None else "heartbeat_timeout")
                if incoming not in done:
                    await asyncio.to_thread(registry.check, connection.link)
                    continue
                frame = _read_frame(incoming.result())
                if last_touch is None:
                    _open_frame(frame, connection.link.bot)
                    display_name = await asyncio.to_thread(registry.record_open, connection.link)
                    answer = connection.ready(display_name)
                    if self._dispatch is not None:
                        from core.handlers.surface_text import TextConversation
                        text = TextConversation(connection, self._dispatch, display_name)
                        answer["manifest"] = {**answer["manifest"], "capabilities": [
                            "heartbeat", "close", "input.text", "request.status", "committed_sentences",
                        ]}
                    last_touch = loop.time()
                elif frame == {"type": "close"}:
                    return
                elif frame == {"type": "heartbeat"}:
                    received = loop.time()
                    if last_heartbeat is not None and (received - last_heartbeat) * 1000 < wire.HEARTBEAT_MIN_INTERVAL_MS:
                        raise wire.SurfaceError("heartbeat_rate_limit", 429)
                    last_heartbeat = received
                    touch = received - last_touch >= ACTIVITY_WRITE_INTERVAL
                    await asyncio.to_thread(registry.check, connection.link, touch=touch)
                    if touch:
                        last_touch = received
                    answer = frame
                else:
                    rid = frame.get("request_id")
                    if text is None or (frame.get("type") not in ("input.text", "request.status")
                                        and not (isinstance(rid, str) and wire.REQUEST_ID.fullmatch(rid))):
                        raise wire.SurfaceError("invalid_frame")
                    try:
                        answer = await text.frame(frame)
                    except wire.SurfaceError as error:
                        policy = wire.request_error_policy(error)
                        if policy == "close":
                            raise
                        answer = {"type": "request.error", "code": error.code, "retryable": policy == "retry"}
                        rid = frame.get("request_id")
                        if isinstance(rid, str) and wire.REQUEST_ID.fullmatch(rid):
                            answer["request_id"] = rid
                    except Exception:
                        # A frame is the request boundary: fixed service failure,
                        # with correlation retained, not a silent socket timeout.
                        answer = {"type": "request.error", "code": "request_unavailable", "retryable": True}
                        if isinstance(rid, str) and wire.REQUEST_ID.fullmatch(rid):
                            answer["request_id"] = rid
                await asyncio.wait_for(_send_current(websocket, connection, answer), SEND_TIMEOUT)
                deadline = loop.time() + wire.HEARTBEAT_TIMEOUT
                incoming = asyncio.create_task(websocket.receive())
        finally:
            incoming.cancel()
            ended.cancel()
            await asyncio.gather(incoming, ended, return_exceptions=True)


async def _send_current(websocket: WebSocket, connection: Connection, answer: dict) -> None:
    if connection.ended.is_set():
        raise wire.SurfaceError("surface_unauthorized", 401)
    await websocket.send_json(answer)


def _read_frame(message: dict) -> dict:
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    text = message.get("text")
    if text is None:
        raise wire.SurfaceError("invalid_frame")
    try:
        return wire.parse_object(text.encode("utf-8"))
    except UnicodeError:
        raise wire.SurfaceError("invalid_frame") from None


def _open_frame(frame: dict, bot: str) -> None:
    wire.fields(frame, {"type", "protocol", "target"})
    if frame["type"] != "surface.open":
        raise wire.SurfaceError("invalid_frame")
    if frame["protocol"] != wire.PROTOCOL:
        raise wire.SurfaceError("unsupported_protocol")
    if frame["target"] != wire.target(bot):
        raise wire.SurfaceError("target_mismatch")


def register_ipc_routes(app, *, dispatch=None) -> None:
    service = SurfaceService(dispatch)
    routes = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    async def require_ready() -> None:
        from vibe.runtime import database_migration_in_progress

        if await asyncio.to_thread(database_migration_in_progress):
            raise wire.SurfaceError("surface_registry_unavailable", 503)

    @routes.post(wire.VERSION + "/redeem", include_in_schema=False)
    async def redeem(request: Request):
        try:
            if not wire.canonical(request.scope, wire.IPC_PREFIX + wire.VERSION + "/redeem") or not native_headers(request):
                raise wire.SurfaceError("surface_unauthorized", 403)
            await require_ready()
            data = await request_object(request)
            wire.fields(data, {"code", "credential_digest"})
            code, digest = data["code"], _digest(data)
            if not isinstance(code, str) or not wire.TOKEN.fullmatch(code):
                raise wire.SurfaceError("invalid_invitation", 401)
            code_digest = await asyncio.to_thread(registry.precheck_redeem, code, digest)
            return JSONResponse(await service.redeem(code_digest, digest), headers=NO_STORE)
        except wire.SurfaceError as error:
            return error_response(error)

    async def management(request: Request, surface_id: str | None = None):
        path = request.url.path
        try:
            if not wire.canonical(request.scope, path) or not native_headers(request):
                raise wire.SurfaceError("surface_unauthorized", 403)
            await require_ready()
            if surface_id is not None and not wire.SURFACE_ID.fullmatch(surface_id):
                raise wire.SurfaceError("surface_not_found", 404)
            data = await request_object(request)
            if path.endswith("/invitations"):
                result = await service.invite(data)
            elif path.endswith("/rotation"):
                result = await service.rotate(surface_id, data)
            else:
                result = await service.revoke(surface_id, data)
            return JSONResponse(result, headers=NO_STORE)
        except wire.SurfaceError as error:
            return error_response(error)

    for path in ("/invitations", "/links/{surface_id}/rotation", "/links/{surface_id}/revoke"):
        routes.add_api_route(wire.VERSION + path, management, methods=["POST"], include_in_schema=False)

    @routes.websocket(wire.CONVERSATIONS)
    async def conversations(websocket: WebSocket) -> None:
        try:
            if not wire.canonical(websocket.scope, wire.IPC_CONVERSATIONS) or not native_headers(websocket):
                raise wire.SurfaceError("surface_unauthorized", 403)
            credential = wire.bearer(websocket.headers.getlist(wire.IPC_SURFACE_AUTH))
            await require_ready()
            link = await asyncio.to_thread(registry.authenticate, credential)
        except wire.SurfaceError as error:
            return await refuse(websocket, error)
        await service.serve(websocket, link)

    app.mount(wire.IPC_PREFIX, routes)
