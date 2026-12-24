"""Process ownership and lifetime tracking for protected browser work."""

import asyncio
from contextlib import contextmanager
from contextvars import copy_context
from dataclasses import dataclass
import secrets
from threading import Condition

from core import device_channel_release
from core.mobile_health_contract import MobileError

_gate = Condition()
_owner: str | None = None
_role: str | None = None
_accepting = False
_workers: set[object] = set()


def start_owner(role: str) -> str:
    global _owner, _role, _accepting
    with _gate:
        if _owner is not None or _workers:
            raise RuntimeError("Browser workers still own the previous runtime")
        _owner, _role, _accepting = secrets.token_hex(16), role, True
        return _owner


def owner(role: str) -> str | None:
    with _gate:
        return _owner if _accepting and _role == role else None


def stop_owner(incarnation: str | None = None) -> None:
    global _accepting
    with _gate:
        if incarnation is None or incarnation == _owner:
            _accepting = False


def finished() -> bool:
    with _gate:
        return not _workers


def unowned() -> bool:
    with _gate:
        return _owner is None and not _workers


def join_owner(incarnation: str, *, wait: bool = True) -> bool:
    """Release only the stopped incarnation, after its actual work has joined."""
    global _owner, _role
    with _gate:
        if wait:
            _gate.wait_for(lambda: not _workers or _owner != incarnation)
        if _owner != incarnation or _accepting or _workers:
            return False
        _owner = _role = None
        _gate.notify_all()
        return True


def _reserve():
    done = object()
    _workers.add(done)
    return done


def _release(done):
    with _gate:
        _workers.remove(done)
        _gate.notify_all()


@contextmanager
def work(*, expected_role: str | None = None):
    with _gate:
        if not device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL and (
            not _accepting or (expected_role is not None and _role != expected_role)
        ):
            raise MobileError("authorization_unavailable", 503)
        done = _reserve()
    try:
        yield
    finally:
        _release(done)


async def run_sync(function, /, *args, **kwargs):
    """Register before submission; only the executor thread releases the reservation."""
    loop = asyncio.get_running_loop()
    context = copy_context()
    with _gate:
        if _owner is not None and not _accepting:
            raise MobileError("authorization_unavailable", 503)
        done = _reserve()

    def run():
        try:
            return context.run(function, *args, **kwargs)
        finally:
            _release(done)

    try:
        worker = loop.run_in_executor(None, run)
    except BaseException:
        _release(done)
        raise
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        # Consume a late error without reviving the cancelled request. The
        # independent reservation still blocks service-lock release.
        worker.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        raise


class ProtectedOutput:
    """Fence output before handing it to ASGI; admitted bytes may still be in flight."""

    def __init__(self, send):
        self._send = send
        self.generation = device_channel_release.browser_account_loaded_generation()
        self.started = False

    async def send(self, message):
        if message["type"] == "http.response.start" or message.get("body"):
            await run_sync(device_channel_release.require_browser_account_channel, generation=self.generation)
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
_REPLACED_REPRESENTATION_HEADERS = {
    b"content-type", b"content-length", b"content-encoding", b"content-range",
    b"etag", b"trailer", b"transfer-encoding",
}


@dataclass
class AccountProjection:
    """One request's authorization evidence and explicitly public refusal."""

    audience: tuple[str | None, str | None] | None = None
    refusal: MobileError | None = None

    def reject(self, code: str, status: int):
        from starlette.responses import JSONResponse

        self.refusal = MobileError(code, status)
        return JSONResponse({"code": code}, status_code=status)


class AccountOutput:
    """Keep the final ASGI send, not only the route function, inside its owner."""

    def __init__(self, app, *, path, role, path_filter=None, refusal_code=None):
        self.app, self.path, self.role = app, path, role
        self.path_filter = path_filter
        self.refusal_code = refusal_code

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or not scope["path"].startswith(self.path)
                or (self.path_filter is not None and not self.path_filter(scope["path"]))):
            return await self.app(scope, receive, send)
        projection = AccountProjection() if self.refusal_code is not None else None
        if projection is not None:
            # Copying the ASGI scope for a trusted proxy must keep this single
            # slot shared by the inner route and the outer response fence.
            scope = {**scope, ACCOUNT_PROJECTION: projection}
        fenced = (device_channel_release.browser_account_channel_enabled()
                  and not device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL)
        if not fenced and projection is None:
            return await self.app(scope, receive, send)
        from starlette.responses import JSONResponse

        output = ProtectedOutput(send)
        refusal_sent = False

        async def checked_send(message):
            nonlocal refusal_sent
            if refusal_sent:
                return
            if message["type"] == "http.response.start":
                status = message["status"]
                if not 200 <= status < 300:
                    # Earlier authentication and role refusals never become
                    # availability failures, even after an access generation ends.
                    refusal_sent = True
                    refusal = projection.refusal
                    code = refusal.code if refusal and status == refusal.status else "browser_handover_request_refused"
                    safe = JSONResponse({"code": code}, status_code=status)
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
            if not fenced:
                await send(message)
            else:
                await output.send(message)

        if not fenced:
            return await self.app(scope, receive, checked_send)
        try:
            with work(expected_role=self.role):
                if self.refusal_code is None:
                    await run_sync(device_channel_release.require_browser_account_channel, generation=output.generation)
                await self.app(scope, receive, checked_send if projection is not None else output.send)
        except MobileError as error:
            if not output.started:
                code = error.code
                if self.refusal_code is not None and error.status == 503:
                    code = await self.refusal_code(scope) or code
                await JSONResponse({"code": code}, status_code=error.status)(scope, receive, send)
            elif not refusal_sent:
                await output.finish()
