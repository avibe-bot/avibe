"""Credential-free HTTP transport for the protected browser account channel."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import asdict
from ipaddress import IPv4Network

import httpx
from anyio import (
    BrokenResourceError,
    CancelScope,
    ClosedResourceError,
    EndOfStream,
    WouldBlock,
    create_memory_object_stream,
    create_task_group,
    fail_after,
)
from fastapi import FastAPI, Request, Response
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse

from core import browser_channel_runtime, device_channel_release
from core.browser_channel_contract import MAX_PROTECTED_FRAME_BYTES, Click, _unique_object
from core.browser_credential_ipc import seal_credential
from core.mobile_health_contract import MobileError, object_fields
from vibe import internal_client
from vibe.browser_channel_identity import credential_digest, load_registered_browser_identity, require_current_registration
from vibe.browser_lan_addresses import direct_peer
from vibe.browser_noise import BrowserNoise, InvalidBrowserTransport, MAX_MESSAGE_BYTES, MAX_PLAINTEXT_BYTES
from vibe.connection_settings import suspend_elapsed

CONNECTION_PATH = browser_channel_runtime.RELAY_CONNECTION_PATH
CONNECTION_METHODS = ("GET", "POST", "OPTIONS")
STREAM_HEADER = "X-Avibe-Stream"
EXTENSION_ORIGINS_ENV = "AVIBE_BROWSER_EXTENSION_ORIGINS"
_OFFICIAL_EXTENSION_ORIGIN = "chrome-extension://badbncpidahpfhacoplbflhiagoknoem"
_EXTENSION_ORIGIN = re.compile(r"chrome-extension://[a-p]{32}")
_BINARY = "application/octet-stream"
_DOWNLINK_PREAMBLE = b"AVB2"
_MAX_STREAMS = 32
_MAX_PROVISIONAL_STREAMS = 8
_MAX_PROVISIONAL_PER_LAN_PEER = 2
_LAN_OPEN_WINDOW = 10
_MAX_OPENS_PER_LAN_WINDOW = 10
_MAX_TRACKED_LAN_PEERS = 128
_QUEUE_SIZE = 8
_CHUNK_BYTES = MAX_PLAINTEXT_BYTES - 1
_MORE = 0
_FINAL = 1
_FRAME_TIMEOUT = 5
_CHALLENGE_TTL = 60
_SILENCE_TIMEOUT = 30
_BOOTSTRAP_TIMEOUT = 90
_LINK_ERRORS = {"invalid_assertion", "credential_reused", "credential_retired", "authorization_unavailable", "new_device_waits", "new_device_asks"}
_INVALID_ATTACH_LINK = {"account_changed", "target_changed", "invalid_link"}


def _tell_the_owner() -> None:
    """The controller wrote down that somebody new waits. The open pages, the notice and the mail go out from this process."""
    from vibe.new_device_notices import notify_committed
    from vibe.ui_server import _tell_devices_waiting

    _tell_devices_waiting()
    notify_committed()


def _require_browser_stream(registration, generation):
    device_channel_release.require_browser_account_channel(generation=generation)
    require_current_registration(registration)


class _ProtectedStream:
    def __init__(
        self, transport: BrowserNoise,
        receive_message: Callable[[], Awaitable[bytes]],
        send_message: Callable[[bytes], Awaitable[None]],
        *, generation: str | bool | None,
    ):
        self.generation = generation
        self.transport = transport
        self._receive_message = receive_message
        self._send_message = send_message
        self.send_lock = asyncio.Lock()

    async def read(self) -> dict:
        plaintext = bytearray()
        while True:
            chunk = await self._receive_message()
            if len(chunk) < 2 or len(chunk) > MAX_PLAINTEXT_BYTES:
                raise InvalidBrowserTransport
            marker, size = chunk[0], len(plaintext) + len(chunk) - 1
            if (marker not in (_MORE, _FINAL) or size > MAX_PROTECTED_FRAME_BYTES
                    or (marker == _MORE and size == MAX_PROTECTED_FRAME_BYTES)):
                raise InvalidBrowserTransport
            plaintext.extend(memoryview(chunk)[1:])
            if marker == _FINAL:
                break
        try:
            frame = json.loads(plaintext.decode("utf-8"), object_pairs_hook=_unique_object)
            if not isinstance(frame, dict):
                raise ValueError
            return frame
        except (ValueError, RecursionError):
            raise MobileError("invalid_frame") from None

    async def send(self, frame: dict) -> None:
        plaintext = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(plaintext) > MAX_PROTECTED_FRAME_BYTES:
            raise InvalidBrowserTransport
        async with self.send_lock:
            for offset in range(0, len(plaintext), _CHUNK_BYTES):
                end = offset + _CHUNK_BYTES
                marker = _FINAL if end >= len(plaintext) else _MORE
                await self._send_message(self.transport.encrypt(bytes((marker,)) + plaintext[offset:end]))


async def _bootstrap(stream: _ProtectedStream, registration) -> str:
    challenge = None
    deadline = 0.0
    attempted = False
    scope = {
        "binding_id": registration.binding_id, "key_version": registration.key_version, "receipt_id": registration.receipt_id,
    }
    while True:
        frame = (await asyncio.wait_for(stream.read(), timeout=_FRAME_TIMEOUT)
                 if challenge is None else await stream.read())
        kind = frame.get("type")
        if kind == "link_challenge" and challenge is None and not attempted:
            object_fields(frame, {"type"})
            challenge = secrets.token_urlsafe(32)
            deadline = suspend_elapsed() + _CHALLENGE_TTL
            await stream.send({"type": "link_challenge", "challenge": challenge, "expires_in": _CHALLENGE_TTL})
        elif kind == "link":
            object_fields(frame, {"type", "assertion", "credential"})
            if challenge is None or suspend_elapsed() >= deadline:
                raise MobileError("invalid_assertion", 401)
            consumed, challenge, attempted = challenge, None, True
            await internal_client.browser_channel_request("account-install", {
                **scope, "challenge": consumed, "assertion": frame["assertion"],
                "digest": credential_digest(frame["credential"]),
            }, generation=stream.generation)
            await stream.send({"type": "linked"})
        elif kind == "authenticate":
            object_fields(frame, {"type", "credential"})
            credential = frame["credential"]
            # Reject malformed input before allocating a one-use recipient.
            credential_digest(credential)
            exchange = await internal_client.browser_channel_request("account-recipient", {}, generation=stream.generation)
            result = await internal_client.browser_channel_request("account-ticket", {
                **scope, "recipient": exchange["recipient"],
                "sealed_credential": seal_credential(exchange["recipient"], credential),
            }, generation=stream.generation)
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
                values = {key: value for key, value in asdict(click).items() if value is not None}
                result = await internal_client.browser_channel_request("click", {**data, **values}, generation=stream.generation)
                await stream.send(result)
            elif kind in {"hold.take_back", "hold.recover"}:
                operation = "take-back" if kind == "hold.take_back" else "hold-recover"
                result = await internal_client.browser_channel_request(operation, {**data, "frame": frame}, generation=stream.generation)
                if result.get("type"):
                    await stream.send(result)
            elif kind == "browser.result":
                try:
                    await internal_client.browser_channel_request("snapshot-result", {**data, "frame": frame}, generation=stream.generation)
                except UnicodeError:
                    raise MobileError("invalid_frame") from None
            elif kind == "link.revoke":
                object_fields(frame, {"type"})
                await internal_client.browser_channel_request("account-revoke", data, generation=stream.generation)
                await stream.send({"type": "link.revoked"})
                return
            else:
                raise MobileError("invalid_frame")
        except MobileError as error:
            if error.code not in {"invalid_frame", "invalid_payload"}:
                raise
            await stream.send({"type": "error", "code": "invalid_frame"})


async def _run_stream(stream, ticket, on_ready):
    async with aclosing(internal_client.browser_channel_events(ticket, generation=stream.generation)) as events:
        try:
            with fail_after(_FRAME_TIMEOUT):
                ready = await anext(events)
        except TimeoutError:
            raise MobileError("authorization_unavailable", 503) from None
        if ready.get("type") != "ready":
            code = ready.get("code") if ready.get("type") == "refused" else None
            if isinstance(code, str) and code in _INVALID_ATTACH_LINK:
                raise MobileError("invalid_link", 403)
            # A duplicate live stream, unavailable registry, or stale internal
            # ticket says nothing about the browser's saved credential.
            raise MobileError("authorization_unavailable", 503)
        on_ready()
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


class _HttpTransport:
    """Own one Noise state and its bounded queues for the lifetime of the GET."""

    def __init__(
        self, registration, origin: str, endpoint: tuple[str, int] | None = None, peer: str | None = None,
        *, generation: str | bool | None,
    ):
        self.registration = registration
        self.origin = origin
        self.endpoint = endpoint
        self.peer = peer
        self.generation = generation
        self.noise = BrowserNoise(self._respond)
        self.uplink, self.incoming = create_memory_object_stream[bytes](_QUEUE_SIZE)
        self.outgoing, self.downlink = create_memory_object_stream[bytes](_QUEUE_SIZE)
        self.protected = _ProtectedStream(self.noise, self.read, self.send, generation=generation)
        self.handshake = asyncio.Event()
        self.worker = None
        self.posting = False
        self.closed = False
        self.aborted = False
        self.ready = False

    def mark_ready(self) -> None:
        self.ready = True

    async def require_live(self) -> None:
        if self.aborted:
            raise InvalidBrowserTransport
        try:
            await asyncio.to_thread(_require_browser_stream, self.registration, self.generation)
        except (MobileError, OSError, ValueError):
            self.abort()
            raise InvalidBrowserTransport from None
        if self.aborted:
            raise InvalidBrowserTransport

    async def _watch_retirement(self) -> None:
        while not self.closed:
            await asyncio.sleep(1.0)
            try:
                await self.require_live()
            except InvalidBrowserTransport:
                return

    async def _respond(self, packet: bytes):
        result = await self.registration.respond(packet)
        await self.require_live()
        return result

    async def read(self) -> bytes:
        plaintext = await self.incoming.receive()
        await self.require_live()
        return plaintext

    async def send(self, packet: bytes) -> None:
        await self.require_live()
        with fail_after(_SILENCE_TIMEOUT):
            await self.outgoing.send(packet)

    async def accept(self, packet: bytes) -> None:
        await self.require_live()
        if not self.handshake.is_set():
            response = await self.noise.handshake(packet)
            await self.send(response)
            self.handshake.set()
        else:
            await self.uplink.send(self.noise.decrypt(packet))

    @staticmethod
    def _discard(receiver) -> None:
        with receiver:
            try:
                while True:
                    receiver.receive_nowait()
            except (WouldBlock, ClosedResourceError, EndOfStream):
                pass

    def abort(self) -> None:
        if self.aborted:
            return
        self.closed = self.aborted = True
        self.noise.close()
        self._discard(self.downlink)
        self._discard(self.incoming)
        self.uplink.close()
        self.outgoing.close()
        if self.worker is not None and self.worker is not asyncio.current_task() and not self.worker.done():
            self.worker.cancel()

    async def run(self) -> None:
        retirement = asyncio.create_task(self._watch_retirement())
        try:
            await asyncio.wait_for(self.handshake.wait(), timeout=_FRAME_TIMEOUT)
            await self.require_live()
            ticket = await asyncio.wait_for(_bootstrap(self.protected, self.registration), timeout=_BOOTSTRAP_TIMEOUT)
            await self.require_live()
            await _run_stream(self.protected, ticket, self.mark_ready)
        except MobileError as error:
            code = error.code if error.code in _LINK_ERRORS else "invalid_link"
            if isinstance(error, internal_client.BrowserChannelRouteUnavailable) or error.status >= 500:
                code = "authorization_unavailable"
            elif error.code in {"invalid_payload", "invalid_frame"}:
                code = "invalid_frame"
            elif code == "new_device_asks":
                _tell_the_owner()
                code = "new_device_waits"
            try:
                await self.protected.send({"type": "error", "code": code})
            except (TimeoutError, BrokenResourceError, ClosedResourceError, InvalidBrowserTransport):
                pass
        except (asyncio.TimeoutError, TimeoutError, InvalidBrowserTransport, OSError,
                StopAsyncIteration, BrokenResourceError, ClosedResourceError,
                internal_client.InternalServerUnavailable, httpx.TransportError, EndOfStream):
            self.abort()
        finally:
            self.closed = True
            self.noise.close()
            self._discard(self.incoming)
            self.uplink.close()
            self.outgoing.close()
            retirement.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(retirement, return_exceptions=True)


class _DownlinkResponse(StreamingResponse):
    def __init__(self, stream, streams, token, headers, lan: bool = False):
        self.stream = stream
        self.streams = streams
        self.token = token
        self.lan = lan
        super().__init__(self.frames(), media_type=_BINARY, headers={
            **headers, STREAM_HEADER: token, "X-Accel-Buffering": "no",
        })

    async def frames(self):
        try:
            yield _DOWNLINK_PREAMBLE
            async for message in self.stream.downlink:
                await self.stream.require_live()
                yield len(message).to_bytes(4, "big") + message
        except (ClosedResourceError, InvalidBrowserTransport):
            return

    async def __call__(self, scope, receive, send):
        # Register before sending the response. The client can start the first
        # POST as soon as it verifies the preamble.
        if _at_stream_capacity(self.streams, self.stream.peer if self.lan else None) or self.token in self.streams:
            headers = {name: value for name, value in self.headers.items() if name.lower() != STREAM_HEADER.lower()}
            await Response(status_code=503, headers=headers)(scope, receive, send)
            return
        stream = self.streams[self.token] = self.stream
        try:
            if not await asyncio.to_thread(
                device_channel_release.browser_account_channel_available, generation=stream.generation,
            ):
                headers = {name: value for name, value in self.headers.items() if name.lower() != STREAM_HEADER.lower()}
                await Response(status_code=404, headers=headers)(scope, receive, send)
                return
            stream.worker = asyncio.create_task(stream.run(), name="browser-account-downlink")
            output = browser_channel_runtime.ProtectedOutput(send, generation=stream.generation)

            async def send_bounded(message):
                with fail_after(_SILENCE_TIMEOUT):
                    await output.send(message)

            # Listen even when the ASGI server offers disconnect-on-send:
            # there may be nothing to send when the browser closes the GET.
            async with create_task_group() as tasks:
                async def write_frames():
                    try:
                        await self.stream_response(send_bounded)
                    except (MobileError, InvalidBrowserTransport):
                        await output.finish()
                    except OSError:
                        pass
                    finally:
                        tasks.cancel_scope.cancel()

                tasks.start_soon(write_frames)
                await self.listen_for_disconnect(receive)
                tasks.cancel_scope.cancel()
        finally:
            del self.streams[self.token]
            stream.abort()
            if stream.worker is not None:
                with CancelScope(shield=True):
                    await asyncio.gather(stream.worker, return_exceptions=True)


async def _read_packet(request: Request) -> bytes:
    packet = bytearray()
    async for chunk in request.stream():
        if len(packet) + len(chunk) > MAX_MESSAGE_BYTES:
            raise InvalidBrowserTransport
        packet.extend(chunk)
    if not packet:
        raise InvalidBrowserTransport
    return bytes(packet)


def configured_extension_origins() -> str:
    """Return the explicit override or the release-gated store origin."""
    override = os.environ.get(EXTENSION_ORIGINS_ENV)
    if override is not None:
        return override
    return _OFFICIAL_EXTENSION_ORIGIN if device_channel_release.SHIPS_BROWSER_EXTENSION_READY else ""


def _allowed_origin(request: Request) -> str | None:
    origins = request.headers.getlist("origin")
    if len(origins) != 1 or not _EXTENSION_ORIGIN.fullmatch(origins[0]):
        return None
    allowed = configured_extension_origins().split(",")
    return origins[0] if any(origin.strip() == origins[0] for origin in allowed) else None


def _at_stream_capacity(streams: dict[str, _HttpTransport], peer: str | None = None) -> bool:
    return (
        len(streams) >= _MAX_STREAMS
        or sum(not stream.ready for stream in streams.values()) >= _MAX_PROVISIONAL_STREAMS
        or (peer is not None and
            sum(not stream.ready and stream.peer == peer for stream in streams.values()) >= _MAX_PROVISIONAL_PER_LAN_PEER)
    )


class _LanAttempts:
    """Bound the rate and memory used by unsigned stream opens on LAN."""

    def __init__(self):
        self.recent: dict[str, list[float]] = {}

    def admit(self, peer: str, now: float) -> bool:
        for host, attempts in tuple(self.recent.items()):
            fresh = [tick for tick in attempts if tick > now - _LAN_OPEN_WINDOW]
            if fresh:
                self.recent[host] = fresh
            else:
                del self.recent[host]
        if peer not in self.recent and len(self.recent) >= _MAX_TRACKED_LAN_PEERS:
            return False
        attempts = self.recent.setdefault(peer, [])
        if len(attempts) >= _MAX_OPENS_PER_LAN_WINDOW:
            return False
        attempts.append(now)
        return True


async def _post(request: Request, stream: _HttpTransport) -> int:
    if stream.posting:
        stream.abort()
        return 409
    stream.posting = True
    try:
        if request.headers.getlist("content-type") != [_BINARY]:
            raise InvalidBrowserTransport
        with fail_after(_FRAME_TIMEOUT):
            packet = await _read_packet(request)
            if stream.closed:
                return 404
            await stream.accept(packet)
        return 204
    except (BrokenResourceError, ClosedResourceError):
        return 404
    except (InvalidBrowserTransport, ClientDisconnect, TimeoutError):
        stream.abort()
        return 400
    except asyncio.CancelledError:
        stream.abort()
        raise
    finally:
        stream.posting = False


_Bindings = dict[tuple[str, int], IPv4Network | None]


def register_browser_account_channel(
    app, *, local_bindings: _Bindings | Callable[[], _Bindings] | None = None,
    generation=None, accepting=lambda: True,
):
    streams: dict[str, _HttpTransport] = {}
    attempts = _LanAttempts()
    mounted_generation = (
        device_channel_release.browser_account_loaded_generation() if local_bindings is None else generation
    )

    async def connect(request: Request):
        if not accepting() or not await asyncio.to_thread(
            device_channel_release.browser_account_channel_available, generation=mounted_generation,
        ):
            return Response(status_code=404)
        endpoint = None
        peer = None
        is_lan = False
        if local_bindings is not None:
            bindings = local_bindings() if callable(local_bindings) else local_bindings
            local = request.scope.get("server")
            if local not in bindings or request.client is None:
                return Response(status_code=403)
            host, port = endpoint = local
            peer = request.client.host
            network = bindings[endpoint]
            is_lan = network is not None
            if (request.headers.getlist("host") != [f"{host}:{port}"]
                    or (network is None and peer != "127.0.0.1")
                    or (network is not None and not direct_peer(peer, network))):
                return Response(status_code=403)
        rejected = (
            "cookie" in request.headers or "authorization" in request.headers
            or request.url.scheme != ("https" if local_bindings is None else "http")
            or request.scope.get("raw_path") != CONNECTION_PATH.encode("ascii")
            or request.scope.get("query_string")
        )
        if local_bindings is None and rejected:
            return Response(status_code=403)
        origin = _allowed_origin(request)
        if origin is None:
            return Response(status_code=403)
        cors = {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Expose-Headers": STREAM_HEADER,
            "Cache-Control": "no-store, no-transform",
            "Vary": "Origin, Access-Control-Request-Method, Access-Control-Request-Headers",
        }

        async def handler():
            if rejected:
                return Response(status_code=403)
            if request.method == "OPTIONS":
                method = request.headers.getlist("access-control-request-method")
                requested = request.headers.getlist("access-control-request-headers")
                keys = {key.strip().lower() for value in requested for key in value.split(",")}
                if method not in (["GET"], ["POST"]) or keys - {"content-type", STREAM_HEADER.lower()}:
                    return Response(status_code=403)
                return Response(status_code=204, headers={
                    "Access-Control-Allow-Methods": "GET, POST",
                    "Access-Control-Allow-Headers": f"Content-Type, {STREAM_HEADER}",
                    "Access-Control-Max-Age": "600",
                })
            if request.method == "POST":
                tokens = request.headers.getlist(STREAM_HEADER)
                stream = streams.get(tokens[0]) if len(tokens) == 1 else None
                if (stream is None or stream.closed or stream.origin != origin
                        or stream.endpoint != endpoint or stream.peer != peer):
                    return Response(status_code=404)
                if projection := request.scope.get(browser_channel_runtime.ACCOUNT_PROJECTION):
                    projection.generation = stream.generation
                return Response(status_code=await _post(request, stream))
            if ((is_lan and peer is not None and not attempts.admit(peer, time.monotonic())) or
                    _at_stream_capacity(streams, peer if is_lan else None)):
                return Response(status_code=503)
            try:
                generation = (
                    await asyncio.to_thread(device_channel_release.select_browser_controller, mounted_generation)
                    if local_bindings is None else mounted_generation
                )
            except MobileError:
                return Response(status_code=503)
            if generation is not True:
                controller = await internal_client.health_identity() or {}
                if (controller.get("browser_account_loaded_generation") != device_channel_release.decision_id(generation)
                        or controller.get("browser_account_controller_generation") != device_channel_release.controller_number(generation)
                        or controller.get("browser_account_controller_id") != device_channel_release.controller_incarnation(generation)
                        or controller.get("browser_account_channel_active") is not True):
                    return Response(status_code=503)
            if not accepting():
                return Response(status_code=404)
            try:
                registration = await asyncio.to_thread(load_registered_browser_identity)
            except MobileError:
                return Response(status_code=503)
            if projection := request.scope.get(browser_channel_runtime.ACCOUNT_PROJECTION):
                projection.generation = generation
            stream = _HttpTransport(registration, origin, endpoint, peer, generation=generation)
            return _DownlinkResponse(stream, streams, secrets.token_urlsafe(16), cors, is_lan)

        response = (
            await app.dispatch_native_request(request, handler, parse_json=False)
            if local_bindings is None else await handler()
        )
        response.headers.update(cors)
        return response

    app.add_api_route(CONNECTION_PATH, connect, methods=CONNECTION_METHODS, include_in_schema=False)


def create_loopback_browser_app(port: int) -> FastAPI:
    return create_local_browser_app({("127.0.0.1", port): None})


def create_local_browser_app(
    bindings: _Bindings | Callable[[], _Bindings], *, generation=None, accepting=lambda: True,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    if generation is None and device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL:
        generation = True  # Isolated fixtures only.
    register_browser_account_channel(app, local_bindings=bindings, generation=generation, accepting=accepting)
    return app
