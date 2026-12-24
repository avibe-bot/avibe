"""Transport an already-authorized SSE response without holding an HTTP slot."""

from collections.abc import Awaitable, Callable
import time

import anyio
from fastapi import WebSocket, WebSocketDisconnect
from starlette.responses import Response, StreamingResponse
from starlette.websockets import WebSocketState

# Only the exact literal text frame "ping" is admitted on ping-enabled sockets.
_PING_FRAME = "ping"
_DEFAULT_PING_MIN_INTERVAL_S = 1.0
_now: Callable[[], float] = time.monotonic


class EventStreamResponse(StreamingResponse):
    """A stream owner may report why a successfully admitted stream ended."""

    websocket_close_code = 1000

    def __init__(self, *args, check_accept, request_ping: Callable[[], None] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.check_accept = check_accept
        self.request_ping = request_ping


async def stream_event_response(
    websocket: WebSocket,
    response_factory: Callable[[], Awaitable[Response]],
    *,
    allow_ping: bool = False,
    ping_min_interval_s: float = _DEFAULT_PING_MIN_INTERVAL_S,
    clock: Callable[[], float] | None = None,
) -> None:
    """Keep HTTP admission, filtering and replay in the original route owner."""
    if (await websocket.receive())["type"] != "websocket.connect":
        return
    close_code = 1000
    transport_closed = False
    request_ping = None

    async def send_response() -> None:
        nonlocal close_code, request_ping, transport_closed
        response = await response_factory()
        if (
            response.status_code != 200
            or not isinstance(response, StreamingResponse)
            or response.media_type != "text/event-stream"
        ):
            close_code = 1008 if response.status_code < 500 else 1011
            return
        try:
            # Preserve cookie renewal performed by the shared HTTP hooks.
            headers = [(key, value) for key, value in response.raw_headers if key.lower() == b"set-cookie"]
            if isinstance(response, EventStreamResponse):
                denial = await response.check_accept()
                if denial is not None:
                    close_code = denial
                    return
            await websocket.accept(headers=headers)
            if isinstance(response, EventStreamResponse):
                request_ping = response.request_ping
            async for chunk in response.body_iterator:
                # Exactly one writer. No lock wait between the generator's final
                # authority check and transport handoff, including ping replies.
                if WebSocketState.DISCONNECTED in (websocket.client_state, websocket.application_state):
                    return
                text = chunk if isinstance(chunk, str) else chunk.decode("utf-8")
                try:
                    await websocket.send_text(text)
                except RuntimeError as exc:
                    # Uvicorn can close before Starlette receives the disconnect.
                    # Only its send-after-close errors rule out a final close frame.
                    if str(exc) not in (
                        "Unexpected ASGI message 'websocket.send', after sending 'websocket.close'.",
                        "Unexpected ASGI message 'websocket.send', after sending 'websocket.close' "
                        "or response already completed.",
                    ):
                        raise
                    transport_closed = True
                    return
            if isinstance(response, EventStreamResponse):
                close_code = response.websocket_close_code
        finally:
            with anyio.CancelScope(shield=True):
                await response.body_iterator.aclose()

    async def wait_for_disconnect() -> None:
        nonlocal close_code
        last_ping_at = float("-inf")
        now_fn = clock or _now
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            text = message.get("text")
            if (
                allow_ping
                and message["type"] == "websocket.receive"
                and message.get("bytes") is None
                and isinstance(text, str)
                and text == _PING_FRAME
            ):
                if request_ping is not None:
                    now = now_fn()
                    if now - last_ping_at >= ping_min_interval_s:
                        last_ping_at = now
                        request_ping()
                continue
            # This is a read-only subscription, never a publish channel.
            close_code = 1008
            return

    # Structured cancellation also covers disconnect during HTTP admission:
    # neither a pending authorization read nor a broker subscriber outlives it.
    async with anyio.create_task_group() as tasks:
        async def run(operation):
            try:
                await operation()
            except WebSocketDisconnect:
                pass
            finally:
                tasks.cancel_scope.cancel()

        tasks.start_soon(run, send_response)
        await run(wait_for_disconnect)

    # Both workers have stopped before this owner closes the socket. A stream
    # ending concurrently with a client message must not send two close frames.
    if (
        not transport_closed
        and websocket.client_state != WebSocketState.DISCONNECTED
        and websocket.application_state != WebSocketState.DISCONNECTED
    ):
        try:
            await websocket.close(code=close_code)
        except WebSocketDisconnect:
            pass
