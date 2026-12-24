"""Live decision fences for protected browser responses."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core import device_channel_release
from core.mobile_health_contract import MobileError

if TYPE_CHECKING:
    from storage.browser_channel_lifecycle import ControllerLifetime


class ProtectedOutput:
    """Fence output before handing it to ASGI; admitted bytes may still be in flight."""

    def __init__(self, send, *, generation):
        self._send = send
        self.generation = generation
        self.started = False

    async def send(self, message):
        if message["type"] == "http.response.start" or message.get("body"):
            await asyncio.to_thread(device_channel_release.require_browser_account_channel, generation=self.generation)
        if message["type"] == "http.response.start":
            # The fence may terminate a reply after its headers; do not
            # promise a byte count that publishing the payload would violate.
            message = {**message, "headers": [(key, value) for key, value in message.get("headers", [])
                                               if key.lower() != b"content-length"]}
        await self._send(message)
        if message["type"] == "http.response.start":
            self.started = True

    async def finish(self):
        if self.started:
            # A denied payload after the headers can only end empty.
            await self._send({"type": "http.response.body", "body": b"", "more_body": False})


ACCOUNT_PROJECTION = "avibe.browser_account_projection"
RELAY_CONNECTION_PATH = "/api/device/v1/browser/connection"
_REPLACED_REPRESENTATION_HEADERS = {
    b"content-type", b"content-length", b"content-encoding", b"content-range",
    b"etag", b"trailer", b"transfer-encoding",
}


@dataclass
class AccountProjection:
    """One request's authorization evidence and explicitly public refusal."""

    generation: str | bool | ControllerLifetime | None
    audience: tuple[str | None, str | None] | None = None
    refusal: tuple[int, dict[str, str | bool]] | None = None

    def reject(self, code: str, status: int, *, field: str = "code"):
        from starlette.responses import JSONResponse

        payload = {field: code}
        if field != "code":
            payload = {"ok": False, **payload}
        self.refusal = status, payload
        return JSONResponse(payload, status_code=status)


class AccountOutput:
    """Keep the final ASGI send bound to the admitted browser decision."""

    def __init__(self, app, *, path, path_filter=None, refusal_code=None, generation=None, relay=False):
        self.app, self.path = app, path
        self.path_filter = path_filter
        self.refusal_code = refusal_code
        self.generation = generation
        self.relay = relay

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or not scope["path"].startswith(self.path)
                or (self.path_filter is not None and not self.path_filter(scope["path"]))):
            return await self.app(scope, receive, send)
        generation = self.generation if self.generation is not None else device_channel_release.browser_account_loaded_generation()
        if self.relay or self.refusal_code is not None:
            projection = AccountProjection(None if self.relay else generation)
        else:
            projection = None
        if projection is not None:
            # Copying the ASGI scope for a trusted proxy must keep this single
            # slot shared by the inner route and the outer response fence.
            scope = {**scope, ACCOUNT_PROJECTION: projection}
        fenced = isinstance(device_channel_release.decision_id(generation), str)
        if not fenced and projection is None:
            return await self.app(scope, receive, send)
        from starlette.responses import JSONResponse

        output = ProtectedOutput(send, generation=generation)
        refusal_sent = False
        passthrough = False

        async def checked_send(message):
            nonlocal refusal_sent, passthrough
            if refusal_sent:
                return
            if passthrough:
                return await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
                if not 200 <= status < 300:
                    if self.relay:
                        # Relay refusals are already empty and include CORS.
                        passthrough = True
                        return await send(message)
                    # Earlier authentication and role refusals never become
                    # availability failures, even after an access generation ends.
                    refusal_sent = True
                    refusal = projection.refusal
                    payload = refusal[1] if refusal and status == refusal[0] else {"code": "browser_handover_request_refused"}
                    safe = JSONResponse(payload, status_code=status)
                    # Publish only the exact typed body or the fixed refusal.
                    # Discard the app's byte stream, including trailers.
                    permits_body = status >= 200 and status != 304
                    headers = [(k, v) for k, v in message.get("headers", [])
                               if k.lower() not in _REPLACED_REPRESENTATION_HEADERS]
                    await send({**message, "headers": headers + (safe.raw_headers if permits_body else []),
                                "trailers": False})
                    output.started = True
                    await send({"type": "http.response.body", "body": safe.body if permits_body else b""})
                    return
            output.generation = projection.generation
            if isinstance(device_channel_release.decision_id(output.generation), str):
                return await output.send(message)
            await send(message)

        try:
            if projection is None:
                await asyncio.to_thread(device_channel_release.require_browser_account_channel, generation=output.generation)
            await self.app(scope, receive, checked_send if projection is not None else output.send)
        except MobileError as error:
            if not output.started:
                code = error.code
                status = error.status
                if self.refusal_code is not None and error.status == 503:
                    refusal = await self.refusal_code(scope)
                    if refusal is not None:
                        code = refusal
                        if code == "not_found":
                            status = 404
                await JSONResponse({"code": code}, status_code=status)(scope, receive, send)
            elif not refusal_sent:
                await output.finish()
