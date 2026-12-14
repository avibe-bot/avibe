"""Private controller routes for the browser channel and its runtime producer."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from sqlite3 import Error as SQLiteError

from anyio import CancelScope
from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import JSONResponse, StreamingResponse

from core import device_channel_release
from core.browser_channel_contract import Click
from core.caller_context import CallerContext, caller_context_from_env, caller_context_from_platform_payload
from core.handlers.browser_channel import BrowserChannel
from core.mobile_health_contract import MobileError, object_fields


async def _events(service, ticket):
    try:
        connection = await service.attach(ticket)
    except MobileError as error:
        yield _frame({"type": "refused", "code": error.code})
        return
    except (SQLAlchemyError, SQLiteError, OSError):
        yield _frame({"type": "refused", "code": "registry_unavailable"})
        return
    try:
        yield _frame({"type": "ready", "device_id": connection.admission.link.device_id, "connection_id": connection.id})
        while True:
            next_frame = asyncio.create_task(connection.frames.get())
            closed = asyncio.create_task(connection.closed.wait())
            try:
                await asyncio.wait((next_frame, closed), return_when=asyncio.FIRST_COMPLETED)
                if closed.done():
                    if service.dropped_count(connection):
                        yield _frame({"type": "error", "code": "event_stream_overflow"})
                    break
                frame = next_frame.result()
            finally:
                next_frame.cancel()
                closed.cancel()
                with CancelScope(shield=True):
                    await asyncio.gather(next_frame, closed, return_exceptions=True)
            if frame["type"] == "handover.offer":
                frame = await service.offer_frame(connection, frame["request_id"])
            if frame is not None:
                yield _frame(frame)
    finally:
        with CancelScope(shield=True):
            await service.detach(connection)


def _frame(data):
    return json.dumps(data, separators=(",", ":")) + "\n"


def _agent_caller(manager, env):
    if not isinstance(env, dict):
        raise MobileError("active_turn_required", 409)
    presented = caller_context_from_env(env)
    entry = manager.in_flight.get(presented.session_id) if presented else None
    if entry is None or entry.task.done() or not entry.logical_turn_id:
        raise MobileError("active_turn_required", 409)
    current = caller_context_from_platform_payload(entry.context.platform_specific, message=entry.context)
    caller = current or CallerContext(presented.session_id)
    if caller.session_id != presented.session_id or (presented.run_id and presented.run_id != caller.run_id):
        raise MobileError("active_turn_required", 409)
    return replace(caller, turn_id=entry.logical_turn_id)


def register_browser_channel_ipc(app, manager, read_body):
    service = manager.browser_channel = BrowserChannel(manager.browser_receiving_turn_live)

    async def dispatch(request: Request, operation: str):
        try:
            if not device_channel_release.SHIPS_BROWSER_CONNECTION:
                raise MobileError("not_found", 404)
            data = await read_body(request, limit=16384)
            if operation == "connection":
                object_fields(data, {"ticket"})
                return StreamingResponse(_events(service, data["ticket"]), media_type="application/x-ndjson")
            if operation == "ticket":
                object_fields(data, {"credential"})
                return {"ticket": await service.issue_ticket(data["credential"])}
            if operation == "click":
                object_fields(data, {"connection_id", "request_id", "target", "decision"})
                connection_id = data.pop("connection_id")
                click = Click.from_frame(_frame({"type": "handover.click", **data}))
                return await service.click(connection_id, click)
            if operation == "agent":
                object_fields(data, {"verb", "target", "caller_env"})
                verb, target = data["verb"], data["target"]
                if not isinstance(target, str) or not target or len(target) > 256:
                    raise MobileError("invalid_payload")
                caller = _agent_caller(manager, data["caller_env"])
                if verb == "request":
                    return await service.create(caller, target)
                if verb == "cancel":
                    await service.cancel(caller, target)
                    return {"request_id": target, "code": "request_cancelled"}
                if verb == "wait-for-user":
                    await service.wait_for_user(caller, target)
                    return {"hold_id": target, "code": "waiting_for_user"}
                if verb == "status":
                    return await service.status(caller, target)
            raise MobileError("not_found", 404)
        except MobileError as error:
            return JSONResponse({"code": error.code}, status_code=error.status)
        except (SQLAlchemyError, SQLiteError, OSError):
            return JSONResponse({"code": "registry_unavailable"}, status_code=503)

    app.add_api_route("/internal/browser-channel/{operation}", dispatch, methods=["POST"])
