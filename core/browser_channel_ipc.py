"""Private controller routes for the browser channel and its runtime producer."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from sqlite3 import Error as SQLiteError

from anyio import CancelScope
from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import StreamingResponse

from core import browser_channel_runtime, device_channel_release
from core.json_response import JSONResponse, event_chunk
from core.browser_channel_contract import MAX_PROTECTED_FRAME_BYTES, Click, HoldProof, SnapshotResult
from core.browser_credential_ipc import CredentialEnvelopes
from core.caller_context import CallerContext, caller_context_from_env, caller_context_from_platform_payload
from core.handlers.browser_channel import AccountGrant, BrowserChannel, CustodyProjection
from core.mobile_health_contract import MobileError, object_fields


async def _events(service, ticket):
    generation = service.generation
    try:
        connection = await service.attach(ticket)
    except MobileError as error:
        yield _frame({"type": "refused", "code": error.code})
        return
    except (SQLAlchemyError, SQLiteError, OSError):
        yield _frame({"type": "refused", "code": "registry_unavailable"})
        return
    supervisor = asyncio.create_task(service.supervise_account(connection)) if connection.admission.account else None
    try:
        if connection.admission.account and not await asyncio.to_thread(device_channel_release.browser_account_channel_available, generation=generation):
            return
        yield _frame({"type": "ready", "device_id": connection.admission.link.device_id, "connection_id": connection.id})
        while True:
            next_frame = asyncio.create_task(connection.frames.get())
            closed = asyncio.create_task(connection.closed.wait())
            try:
                await asyncio.wait((next_frame, closed), return_when=asyncio.FIRST_COMPLETED)
                if closed.done():
                    if connection.admission.account and not await asyncio.to_thread(
                        device_channel_release.browser_account_channel_available, generation=generation,
                    ):
                        break
                    elif connection.terminal_code is not None:
                        yield _frame({"type": "error", "code": connection.terminal_code})
                    elif service.dropped_count(connection):
                        yield _frame({"type": "error", "code": "event_stream_overflow"})
                    break
                frame = next_frame.result()
            finally:
                next_frame.cancel()
                closed.cancel()
                with CancelScope(shield=True):
                    await asyncio.gather(next_frame, closed, return_exceptions=True)
            if frame["type"] == "handover.offer":
                # Account offers have their own final writer. Let it retain
                # the marker for retry when admission is temporarily unknown.
                frame = await service.offer_frame(connection, frame["request_id"])
            else:
                available = connection.admission.account is None or await asyncio.to_thread(
                    device_channel_release.browser_account_channel_available, generation=generation,
                )
                if isinstance(frame, CustodyProjection):
                    frame = await service.custody_frame(connection, frame, stream_available=available)
                elif not available:
                    if frame["type"] in {"hold.ended", "hold.recovery"}:
                        # A terminal or pause receipt cannot leave the peer
                        # attached after the stream loses its release evidence.
                        break
                    continue
                elif frame["type"] == "browser.read":
                    frame = await service.snapshot_frame(connection, frame)
            if frame is not None:
                service.released_frame(connection, frame)
                yield _frame(frame)
    finally:
        with CancelScope(shield=True):
            if supervisor is not None:
                supervisor.cancel()
                await asyncio.gather(supervisor, return_exceptions=True)
            await service.detach(connection)


def _frame(data):
    return event_chunk(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")


def _text(data, key):
    """An optional identifier."""
    value = data.get(key)
    if value is not None and not (isinstance(value, str) and 0 < len(value) <= 256):
        raise MobileError("invalid_payload")
    return value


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


def register_browser_channel_ipc(app, manager, read_body, *, generation=None):
    service = manager.browser_channel = BrowserChannel(
        manager.browser_receiving_turn_live,
        generation=device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL if generation is None else generation,
    )
    envelopes = CredentialEnvelopes()

    async def dispatch(request: Request, operation: str, *, account: bool):
        try:
            if not (account or device_channel_release.SHIPS_BROWSER_CONNECTION):
                raise MobileError("not_found", 404)
            # Leave room for the private IPC wrapper and its connection ID.
            limits = {"account-install": 24576, "snapshot-result": MAX_PROTECTED_FRAME_BYTES + 128}
            data = await read_body(request, limit=limits.get(operation, 16384))
            if operation == "connection":
                object_fields(data, {"ticket"})
                return StreamingResponse(_events(service, data["ticket"]), media_type="application/x-ndjson")
            if operation == "ticket":
                if account:
                    raise MobileError("not_found", 404)
                object_fields(data, {"credential"})
                return {"ticket": await service.issue_ticket(data["credential"])}
            if operation in {
                "account-install", "account-recipient", "account-ticket", "account-revoke", "take-back",
                "snapshot-result", "hold-recover",
            }:
                if not account:
                    raise MobileError("not_found", 404)
                if operation == "account-revoke":
                    object_fields(data, {"connection_id"})
                    await service.revoke_account(data["connection_id"])
                    return {"ok": True}
                if operation in {"hold-recover", "take-back"}:
                    object_fields(data, {"connection_id", "frame"})
                    if not isinstance(data["connection_id"], str) or not isinstance(data["frame"], dict):
                        raise MobileError("invalid_frame")
                    frame = data["frame"]
                    if operation == "hold-recover" and frame.get("type") == "hold.recover":
                        if frame.get("state") == "none":
                            object_fields(frame, {"type", "state"})
                            return await service.recover_hold(data["connection_id"], None)
                        if frame.get("state") == "present":
                            proof = HoldProof.from_fields(frame, {"type", "state"})
                            return await service.recover_hold(data["connection_id"], proof)
                    if (operation == "take-back" and frame.get("type") == "hold.take_back"
                            and frame.get("reason") in ("taken_back", "browser_cancelled")):
                        proof = HoldProof.from_fields(frame, {"type", "reason"}, allow_hold_without_nonce=True)
                        return await service.take_back_account_hold(data["connection_id"], proof, frame["reason"])
                    raise MobileError("invalid_frame")
                if operation == "snapshot-result":
                    object_fields(data, {"connection_id", "frame"})
                    if not isinstance(data["connection_id"], str) or not isinstance(data["frame"], dict):
                        raise MobileError("invalid_frame")
                    await service.snapshot_result(data["connection_id"], SnapshotResult.from_frame(data["frame"]))
                    return {"ok": True}
                if operation == "account-recipient":
                    object_fields(data, set())
                    return {"recipient": envelopes.issue()}
                return await _account_admission(service, envelopes, operation, data)
            if operation == "click":
                object_fields(data, {"connection_id", "request_id", "target", "decision"}, {"consent_nonce"})
                connection_id = data.pop("connection_id")
                click = Click.from_frame(_frame({"type": "handover.click", **data}))
                return await service.click(connection_id, click)
            if operation == "chat" and account:
                local = data.get("local_owner") is True
                fields = {"local_owner"} if local else {"subject", "instance_id"}
                object_fields(data, {"session_id"} | fields, {"hold_id", "room"})
                session_id = data["session_id"]
                identifiers = (session_id,) if local else (session_id, data["subject"], data["instance_id"])
                if not all(isinstance(value, str) and 0 < len(value) <= 256 for value in identifiers):
                    raise MobileError("invalid_payload")
                caller = CallerContext(session_id) if local else CallerContext(
                    session_id, is_remote=True,
                    resource_user_context={"sub": data["subject"], "vibe_instance_id": data["instance_id"]},
                )
                if "hold_id" not in data:
                    return {"handovers": await service.chat_handovers(caller, _text(data, "room"))}
                hold_id = data["hold_id"]
                if not isinstance(hold_id, str) or not hold_id or len(hold_id) > 256:
                    raise MobileError("invalid_payload")
                await service.take_back_from_chat(caller, hold_id)
                return {"ok": True}
            if operation == "agent":
                object_fields(data, {"verb", "target", "caller_env"}, {"occurrence_id", "topic"})
                verb, target = data["verb"], data["target"]
                if not isinstance(target, str) or not target or len(target) > 256:
                    raise MobileError("invalid_payload")
                caller = _agent_caller(manager, data["caller_env"])
                if account:
                    from storage.browser_handover_receipts import reconcile

                    await asyncio.to_thread(reconcile, caller.turn_id)
                if verb == "request":
                    return await service.create(caller, target, _text(data, "topic"))
                if verb == "cancel":
                    return await service.cancel(caller, target)
                if verb == "wait-for-user":
                    await service.wait_for_user(caller, target)
                    return {"hold_id": target, "code": "waiting_for_user"}
                if verb == "continue-with" and account:
                    occurrence = data.get("occurrence_id")
                    if not isinstance(occurrence, str) or not 0 < len(occurrence) <= 256:
                        raise MobileError("invalid_payload")
                    await service.register_continuation(caller, target, occurrence)
                    return {"hold_id": target, "code": "continuation_registered"}
                if verb == "status":
                    return await service.status(caller, target)
                if verb == "snapshot" and account:
                    return JSONResponse(await service.snapshot(caller, target), headers={"Cache-Control": "no-store"})
            raise MobileError("not_found", 404)
        except MobileError as error:
            return JSONResponse({"code": error.code}, status_code=error.status)
        except (SQLAlchemyError, SQLiteError, OSError):
            return JSONResponse({"code": "registry_unavailable"}, status_code=503)

    async def account_fenced_dispatch(request: Request, operation: str):
        generation = service.generation
        try:
            if generation:
                if (operation != "agent" and generation is not True
                        and request.headers.getlist("X-Avibe-Browser-Generation") != [device_channel_release.decision_id(generation)]):
                    raise MobileError("authorization_unavailable", 503)
                number = device_channel_release.controller_number(generation)
                if (operation != "agent" and number is not None
                        and (request.headers.getlist("X-Avibe-Browser-Controller-Generation") != [str(number)]
                             or request.headers.getlist("X-Avibe-Browser-Controller-Id")
                             != [device_channel_release.controller_incarnation(generation)])):
                    raise MobileError("authorization_unavailable", 503)
                await asyncio.to_thread(device_channel_release.require_browser_account_channel, generation=generation)
            response = await dispatch(request, operation, account=bool(generation))
            if generation:
                await asyncio.to_thread(device_channel_release.require_browser_account_channel, generation=generation)
            return response
        except MobileError as error:
            return JSONResponse({"code": error.code}, status_code=error.status)

    app.add_middleware(browser_channel_runtime.AccountOutput, path="/internal/browser-channel/", generation=service.generation)
    app.add_api_route("/internal/browser-channel/{operation}", account_fenced_dispatch, methods=["POST"])


async def _account_admission(service, envelopes, operation, data):
    from core.handlers.browser_account_channel import authenticate_browser_link, install_browser_link
    from vibe.browser_channel_identity import (
        credential_digest, load_registered_browser_identity,
    )

    fields = {"binding_id", "key_version", "receipt_id"}
    if operation == "account-install":
        fields |= {"assertion", "challenge", "digest"}
    else:
        fields |= {"recipient", "sealed_credential"}
    object_fields(data, fields)
    if type(data["key_version"]) is not int:
        raise MobileError("invalid_link", 403)
    decision = await service.capture_decision()
    registration = await asyncio.to_thread(load_registered_browser_identity)
    if (data["binding_id"] != registration.binding_id or data["receipt_id"] != registration.receipt_id
            or data["key_version"] != registration.key_version):
        if operation == "account-ticket":
            # The stream's registration changed before this credential could be checked.
            raise MobileError("authorization_unavailable", 503)
        raise MobileError("invalid_link", 403)
    if operation == "account-install":
        await asyncio.to_thread(
            install_browser_link, registration, data["assertion"], data["challenge"], data["digest"], decision=decision,
        )
        return {"ok": True}
    digest = credential_digest(envelopes.open_once(data["recipient"], data["sealed_credential"]))
    result = await asyncio.to_thread(authenticate_browser_link, registration, digest, decision=decision)
    admission = replace(
        result.admission,
        account=AccountGrant(
            registration.binding_id, registration.key_version, registration.receipt_id,
            result.account_session_id, result.authority, result.checked_at,
            registration.key_fingerprint,
        ),
    )
    return {"ticket": await service.issue_admission_ticket(admission)}
