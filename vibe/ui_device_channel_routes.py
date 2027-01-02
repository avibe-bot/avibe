"""Additive native device routes; no legacy or Agent producer is switched here."""

from __future__ import annotations

import asyncio
import json
import time
from functools import partial
from sqlite3 import DatabaseError as SQLiteError

from fastapi import Request
from starlette.responses import Response

from core import device_channel_release
from core.json_response import JSONResponse
from core.mobile_health_contract import HeldPollStillLocked, MobileError, object_fields
from vibe.health_refusal_log import log_device_503, log_refusal

PREFIX = "/api/device/v1"
LINK_PATH = PREFIX + "/link"
SIGNED_LINK_PATH = '/api/devices/self/link'
SIGNED_APPROVAL_PATH = '/api/devices/self/health-approval'
SIGNED_HEALTH_CONNECT_PATH = '/api/devices/self/health-connect'
CONSENT_PATH = PREFIX + '/requests/consent'
DAYS_PATH = PREFIX + '/health/days'
REDEEM_PATH = PREFIX + '/redeem'
MANIFEST_PATH = PREFIX + '/manifest'
CLAIM_PATH = PREFIX + '/requests/claim'
PROGRESS_PATH = PREFIX + '/requests/progress'
RESULT_PATH = PREFIX + '/requests/result'
CHANNEL_NATIVE_ROUTES = frozenset({('DELETE', LINK_PATH), ('POST', REDEEM_PATH), ('PUT', MANIFEST_PATH),
                                   ('POST', CONSENT_PATH), ('PUT', DAYS_PATH),
                                   ('POST', CLAIM_PATH), ('POST', PROGRESS_PATH), ('POST', RESULT_PATH)})
DEVICE_ROUTE_LABELS = {
    LINK_PATH: 'link', SIGNED_LINK_PATH: 'signed_link', SIGNED_APPROVAL_PATH: 'approval',
    SIGNED_HEALTH_CONNECT_PATH: 'health_connect',
    CONSENT_PATH: 'consent', DAYS_PATH: 'days', REDEEM_PATH: 'redeem', MANIFEST_PATH: 'manifest',
    CLAIM_PATH: 'claim', PROGRESS_PATH: 'progress', RESULT_PATH: 'result',
}
NO_STORE = {"Cache-Control": "no-store"}


def credential(request: Request) -> str:
    from storage import device_channel_registry as registry

    values = request.headers.getlist("authorization")
    if len(values) != 1 or not values[0].startswith("Bearer ") or not registry.TOKEN.fullmatch(values[0][7:]):
        # Not a typed authoritative registry lookup.
        raise MobileError("device_unauthorized", 401)
    return values[0][7:]


def _object(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError
        result[k] = v
    return result


def _reject_constant(_):
    raise ValueError


async def body(request, *, optional=False, limit=16384):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise MobileError("invalid_payload", 413)
        raw.extend(chunk)
    if optional and not raw:
        return {}
    if request.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
        raise MobileError("invalid_payload")
    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_reject_constant)
        # JSON escapes can introduce lone surrogates despite valid transport bytes.
        # Check keys and values at ingress, before selecting any request or device.
        json.dumps(parsed, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, RecursionError):
        raise MobileError("invalid_payload") from None
    if type(parsed) is not dict:
        raise MobileError("invalid_payload")
    return parsed


def _close(token, code):
    if not device_channel_release.SHIPS_V1:
        raise MobileError('not_found', 404)
    from storage import device_channel_registry as registry
    from storage.db import get_cached_sqlite_engine

    # Complete the commit before emitting an ACK; an uncertain commit is retryable.
    with get_cached_sqlite_engine().begin() as main:
        main.exec_driver_sql("BEGIN IMMEDIATE")
        ended = registry.close_admission(main, token, int(time.time()), code=code)
    if ended:
        from core.handlers.device_health_transaction import changed
        changed()


def _live_role(context):
    """What this person may do here at this moment. Never from cache or the grace of an outage."""
    from vibe import remote_access
    from vibe.authorization import context_from_session_payload
    from vibe.ui_server import _load_remote_access_config, g

    answer = remote_access.resolve_current_authorization(
        _load_remote_access_config(), getattr(g, 'remote_session_identity', None) or {}, require_live=True)
    if answer.state == 'unavailable':
        raise MobileError('instance_eligibility_unavailable', 503)
    live = context_from_session_payload(answer.payload) if answer.current else None
    if live is None or (live.subject, live.instance_id) != (context.subject, context.instance_id):
        raise MobileError('instance_not_eligible', 403)
    return live


def guard_workbench_document(scope, send):
    if scope['type'] != 'http':
        return send
    from starlette.datastructures import MutableHeaders
    document = scope['avibe.workbench_document'] = {}

    async def guarded(message):
        if message['type'] == 'http.response.start':
            headers = MutableHeaders(scope=message)
            mark = headers.getlist('x-avibe-workbench')
            if mark:
                del headers['x-avibe-workbench']
            if (message['status'] == 200 and document.get('stamp') and mark == [document['stamp']]
                    and len(types := headers.getlist('content-type')) == 1
                    and types[0].partition(';')[0].strip().lower() == 'text/html'):
                headers['X-Avibe-Workbench'] = '1'
        await send(message)

    return guarded


async def _attached_claim(request, operation, token, data, *, open_source, ticket):
    from anyio import from_thread, to_thread
    from core.handlers.device_schedule import PollAttachment
    from vibe.ui_server import device_listener_ticket
    detached = PollAttachment()

    def recheck():
        # The poll worker holds neither writer. Run the async proof on its parent ASGI loop.
        if from_thread.run(device_listener_ticket) != ticket:
            raise MobileError('device_channel_not_ready', 503)

    async def disconnect():
        while (await request.receive())['type'] != 'http.disconnect':
            pass
        detached.signal()
        await asyncio.to_thread(detached.set)

    listener = asyncio.create_task(disconnect())
    try:
        return await to_thread.run_sync(partial(operation, token, data, detached=detached, open_source=open_source,
                                                recheck=recheck))
    finally:
        detached.signal()
        await asyncio.to_thread(detached.set)
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)


def register_device_channel_routes(app):
    async def dispatch(request: Request):
        async def handler():
            started = time.monotonic()
            from sqlalchemy.exc import SQLAlchemyError
            from storage.compatibility import CompatibilityEpochError
            from storage.migrations import (
                DatabaseDiskFullError,
                IncompatibleDatabaseRevisionError,
                UnsafeDefaultStateMigrationError,
            )
            from vibe.ui_server import device_listener_ticket

            path = request.scope['path']
            native = (request.method, path) in CHANNEL_NATIVE_ROUTES
            proved = False
            link = None

            def remember_link(row):
                # Reuse the credential lookup; malformed requests must not trigger another one.
                nonlocal link
                link = {'device_id': row['device_id'], 'manifest': row['manifest']}

            def reply(payload, status=200, headers=NO_STORE):
                if native and proved:
                    payload = {**payload, 'device_channel': 1}
                return JSONResponse(payload, status_code=status, headers=headers)

            try:
                from core.handlers import devices
                from storage.device_cutover import open_paired_source
                if request.scope.get('raw_path') != path.encode('ascii') or request.scope.get('query_string'):
                    raise MobileError('device_unauthorized', 401)
                signed = path in {SIGNED_LINK_PATH, SIGNED_APPROVAL_PATH, SIGNED_HEALTH_CONNECT_PATH}
                if signed:
                    # Signed session, origin and CSRF checks ran in the shared dispatcher.
                    from vibe.ui_server import _device_viewer, _request_authorization_context
                    viewer = _device_viewer()
                    if not viewer or not viewer[1] or not viewer[3]:
                        raise MobileError('instance_not_eligible', 403)
                ticket = await device_listener_ticket()
                if not ticket:
                    raise MobileError('device_channel_not_ready', 503)
                proved = True
                if signed:
                    data = await body(request, optional=path == SIGNED_HEALTH_CONNECT_PATH, limit=4096)
                    context = _request_authorization_context()
                    if path != SIGNED_LINK_PATH and context is not None and not context.owns_instance:
                        # His role as avibe.bot has it now, not as this session remembers it. For the owner the
                        # handler asks avibe.bot itself.
                        context = await asyncio.to_thread(_live_role, context)
                    if path == SIGNED_APPROVAL_PATH:
                        result = await asyncio.to_thread(devices.issue_health_approval, context, viewer, data, open_source=open_paired_source)
                    elif path == SIGNED_HEALTH_CONNECT_PATH:
                        object_fields(data, set())
                        result = await asyncio.to_thread(devices.request_self_health_connect, context, viewer, open_source=open_paired_source)
                    else:
                        result = await asyncio.to_thread(devices.issue_paired_link, viewer, context.instance_id, data)
                elif path == REDEEM_PATH:
                    prior = credential(request) if 'authorization' in request.headers else None
                    data = await body(request, limit=4096)
                    result = await asyncio.to_thread(
                        devices.redeem_link, data, prior, open_source=open_paired_source,
                    )
                elif path in {MANIFEST_PATH, CONSENT_PATH, DAYS_PATH}:
                    token = credential(request)
                    data = await body(request, limit=256 * 1024 if path == DAYS_PATH else 16384)
                    operation = {MANIFEST_PATH: devices.report_manifest, CONSENT_PATH: devices.consume_health_consent,
                                 DAYS_PATH: partial(devices.upload_health_days, on_link=remember_link)}[path]
                    result = await asyncio.to_thread(operation, token, data, open_source=open_paired_source)
                elif path in {CLAIM_PATH, PROGRESS_PATH, RESULT_PATH}:
                    from core.handlers import device_schedule
                    token = credential(request)
                    data = await body(request)
                    operation = {CLAIM_PATH: device_schedule.claim_once, PROGRESS_PATH: device_schedule.progress,
                                 RESULT_PATH: partial(device_schedule.result, on_link=remember_link)}[path]
                    if path == CLAIM_PATH:
                        from vibe.ui_compat import g
                        waiting_poll = type(data.get('wait_seconds')) is int and data['wait_seconds'] > 0
                        try:
                            result = await _attached_claim(request, operation, token, data, open_source=open_paired_source, ticket=ticket)
                        except MobileError as err:
                            if waiting_poll and err.code == 'poll_detached':
                                g.api_expected_long_poll = True
                            raise
                        if waiting_poll:
                            g.api_expected_long_poll = True
                    else:
                        result = await asyncio.to_thread(operation, token, data, open_source=open_paired_source)
                elif path == LINK_PATH:
                    from storage import device_channel_registry as registry

                    token = credential(request)
                    data = await body(request, optional=True, limit=4096)
                    object_fields(data, set(), {'code'})
                    if 'code' in data and (not isinstance(data['code'], str) or not registry.TOKEN.fullmatch(data['code'])):
                        raise MobileError('invalid_payload')
                    await asyncio.to_thread(_close, token, data.get('code'))
                    return Response(status_code=204, headers=NO_STORE)
                return reply(result)
            except MobileError as err:
                if path in {DAYS_PATH, RESULT_PATH} and 400 <= err.status < 500:
                    from storage.device_health_data import stored_manifest
                    version = None
                    if link is not None:
                        try:
                            version = stored_manifest(link).get('app_version')
                        except MobileError:
                            pass  # Diagnostics must not replace the original refusal.
                    log_refusal('device_upload' if path == DAYS_PATH else 'device_result', err,
                                link['device_id'] if link is not None else None, version)
                if err.code == 'device_channel_not_ready':
                    answer = {'ok': False, 'code': err.code, 'device_channel': 0}
                    from vibe.device_quiet_home import link_refusal_hint
                    if hint := await asyncio.to_thread(link_refusal_hint):
                        answer['hint'] = hint  # Additive: a client that ignores it behaves as before.
                    response = JSONResponse(answer, status_code=503, headers={**NO_STORE, 'Retry-After': '2'})
                else:
                    headers = {**NO_STORE, 'Retry-After': '1'} if isinstance(err, HeldPollStillLocked) else NO_STORE
                    response = reply({'ok': False, 'code': err.code}, err.status, headers)
                if response.status_code == 503 and not isinstance(err, HeldPollStillLocked):
                    log_device_503(path, err, started, response.headers.get('Retry-After'))
                return response
            except (
                SQLAlchemyError,
                SQLiteError,
                OSError,
                CompatibilityEpochError,
                IncompatibleDatabaseRevisionError,
                DatabaseDiskFullError,
                UnsafeDefaultStateMigrationError,
            ) as err:
                response = reply({'ok': False, 'code': 'registry_unavailable'}, 503, {**NO_STORE, 'Retry-After': '30'})
                log_device_503(path, err, started, response.headers.get('Retry-After'))
                return response

        return await app.dispatch_native_request(request, handler, parse_json=False)

    for method, path in sorted(CHANNEL_NATIVE_ROUTES | {('POST', SIGNED_LINK_PATH), ('POST', SIGNED_APPROVAL_PATH), ('POST', SIGNED_HEALTH_CONNECT_PATH)}):
        app.add_api_route(path, dispatch, methods=[method], include_in_schema=False)
