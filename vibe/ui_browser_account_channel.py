"""Credential-free WebSocket upgrade and the protected browser account channel."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from contextlib import aclosing
from dataclasses import asdict

import httpx
from anyio import CancelScope
from fastapi import WebSocket, WebSocketDisconnect

from core import device_channel_release
from core.browser_channel_contract import Click, _unique_object
from core.mobile_health_contract import MobileError, object_fields
from vibe import internal_client
from vibe.browser_channel_identity import credential_digest, load_registered_browser_identity
from vibe.browser_noise import BrowserNoise, InvalidBrowserTransport, SUBPROTOCOL
from vibe.ui_browser_channel_routes import SOCKET_PATH, refuse_upgrade

_CHALLENGE_TTL = 60
_SILENCE_TIMEOUT = 30
_BOOTSTRAP_TIMEOUT = 90
_LINK_ERRORS = {"invalid_assertion", "credential_reused", "authorization_unavailable"}


class _ProtectedSocket:
    def __init__(self, websocket: WebSocket, transport: BrowserNoise):
        self.websocket = websocket
        self.transport = transport
        self.send_lock = asyncio.Lock()

    async def read(self) -> dict:
        raw = await _read_binary(self.websocket)
        plaintext = self.transport.decrypt(raw)
        try:
            frame = json.loads(plaintext.decode("utf-8"), object_pairs_hook=_unique_object)
            if not isinstance(frame, dict):
                raise ValueError
            return frame
        except (ValueError, RecursionError):
            raise MobileError("invalid_frame") from None

    async def send(self, frame: dict) -> None:
        plaintext = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        async with self.send_lock:
            await self.websocket.send_bytes(self.transport.encrypt(plaintext))


async def _read_binary(websocket):
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1001))
    data = message.get("bytes")
    if not isinstance(data, bytes):
        raise InvalidBrowserTransport
    return data


async def _bootstrap(stream: _ProtectedSocket, registration) -> str:
    challenge = None
    deadline = 0.0
    attempted = False
    scope = {"binding_id": registration.binding_id, "key_version": registration.key_version}
    while True:
        frame = await stream.read()
        kind = frame.get("type")
        if kind == "link_challenge" and challenge is None and not attempted:
            object_fields(frame, {"type"})
            challenge = secrets.token_urlsafe(32)
            deadline = time.monotonic() + _CHALLENGE_TTL
            await stream.send({"type": "link_challenge", "challenge": challenge, "expires_in": _CHALLENGE_TTL})
        elif kind == "link":
            object_fields(frame, {"type", "assertion", "credential"})
            if challenge is None or time.monotonic() >= deadline:
                raise MobileError("invalid_assertion", 401)
            consumed, challenge, attempted = challenge, None, True
            await internal_client.browser_channel_request("account-install", {
                **scope, "challenge": consumed, "assertion": frame["assertion"],
                "digest": credential_digest(frame["credential"]),
            })
            await stream.send({"type": "linked"})
        elif kind == "authenticate":
            object_fields(frame, {"type", "credential"})
            result = await internal_client.browser_channel_request("account-ticket", {
                **scope, "digest": credential_digest(frame["credential"]),
            })
            return result["ticket"]
        else:
            raise MobileError("invalid_frame")


async def _from_browser(stream, connection_id):
    deadline = time.monotonic() + _SILENCE_TIMEOUT
    last_ping = -1
    while True:
        try:
            frame = await asyncio.wait_for(stream.read(), timeout=max(0, deadline - time.monotonic()))
            kind = frame.get("type")
            data = {"connection_id": connection_id}
            if kind == "ping":
                object_fields(frame, {"type", "seq"})
                seq = frame["seq"]
                if type(seq) is not int or not last_ping < seq < 2**53:
                    raise MobileError("invalid_frame")
                last_ping = seq
                deadline = time.monotonic() + _SILENCE_TIMEOUT
                await stream.send({"type": "pong", "seq": seq})
            elif kind == "handover.click":
                click = Click.from_frame(json.dumps(frame, ensure_ascii=False))
                await stream.send(await internal_client.browser_channel_request("click", {**data, **asdict(click)}))
            elif kind == "hold.take_back":
                object_fields(frame, {"type", "hold_id", "reason"})
                await internal_client.browser_channel_request("take-back", {
                    **data, "hold_id": frame["hold_id"], "reason": frame["reason"],
                })
            elif kind == "link.revoke":
                object_fields(frame, {"type"})
                await internal_client.browser_channel_request("account-revoke", data)
                await stream.send({"type": "link.revoked"})
                return
            else:
                raise MobileError("invalid_frame")
        except MobileError as error:
            if error.code not in {"invalid_frame", "invalid_payload"}:
                raise
            await stream.send({"type": "error", "code": "invalid_frame"})


async def _run_stream(stream, ticket):
    async with aclosing(internal_client.browser_channel_events(ticket)) as events:
        ready = await anext(events)
        if ready.get("type") != "ready":
            raise MobileError("invalid_link", 403)
        await stream.send({"type": "ready"})

        async def from_instance():
            async for frame in events:
                await stream.send(frame)

        tasks = (asyncio.create_task(_from_browser(stream, ready["connection_id"])),
                 asyncio.create_task(from_instance()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(*tasks, return_exceptions=True)


def register_browser_account_channel(app):
    # Prevent unauthenticated sockets from retaining unbounded handshake state.
    active_bootstraps = 0

    async def connect(websocket: WebSocket):
        nonlocal active_bootstraps
        if (
            not device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL
            or refuse_upgrade(websocket.scope)
            or websocket.url.scheme != "wss"
            or websocket.scope.get("raw_path") != SOCKET_PATH.encode("ascii")
            or websocket.scope.get("query_string")
            or websocket.scope.get("subprotocols") != [SUBPROTOCOL]
            or active_bootstraps >= 32
        ):
            await websocket.close(code=1008)
            return
        stream = None
        active_bootstraps += 1
        try:
            try:
                registration = await asyncio.to_thread(load_registered_browser_identity)
                transport = BrowserNoise(registration.private_key)
                await websocket.accept(subprotocol=SUBPROTOCOL)
                await websocket.send_bytes(transport.handshake(
                    await asyncio.wait_for(_read_binary(websocket), timeout=5),
                ))
                stream = _ProtectedSocket(websocket, transport)
                ticket = await asyncio.wait_for(_bootstrap(stream, registration), timeout=_BOOTSTRAP_TIMEOUT)
            finally:
                active_bootstraps -= 1
            await _run_stream(stream, ticket)
            await websocket.close(code=1000)
        except WebSocketDisconnect:
            pass
        except MobileError as error:
            if stream is not None:
                code = error.code if error.code in _LINK_ERRORS else "invalid_link"
                if error.status >= 500:
                    code = "authorization_unavailable"
                elif error.code in {"invalid_payload", "invalid_frame"}:
                    code = "invalid_frame"
                await stream.send({"type": "error", "code": code})
            await websocket.close(code=1008)
        except (asyncio.TimeoutError, InvalidBrowserTransport, OSError, StopAsyncIteration,
                internal_client.InternalServerUnavailable, httpx.TransportError):
            await websocket.close(code=1008)

    app.add_api_websocket_route(SOCKET_PATH, connect)
