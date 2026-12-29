"""Settings-authorized ACP trial. No route here installs or authenticates a peer."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict
from typing import TYPE_CHECKING

import anyio
from fastapi import Request
from starlette.responses import StreamingResponse

from core.json_response import JSONResponse
from vibe.assistant_settings import TrialReceipts, command_arguments
from vibe.desktop_backends import safe_process_environment
from vibe.ui_compat import g

if TYPE_CHECKING:
    from modules.agents.acp.trial import TrialProgress

BASE = "/api/settings/assistants"
_receipts = TrialReceipts()
_slots = threading.BoundedSemaphore(4)
_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _error(key: str, status: int):
    return JSONResponse({"ok": False, "error": key}, status_code=status, headers=_headers)


def _load_trial_command():
    from modules.agents.acp.trial import try_command

    return try_command


async def _result(argv, message, actor, progress: Callable[[TrialProgress], None] | None = None):
    # Keep the first import of the agent stack off the ASGI loop.
    try_command = await asyncio.to_thread(_load_trial_command)
    # Only the trial working directory is disposable; native login configuration
    # stays discoverable at the user's normal platform/XDG paths.
    env = safe_process_environment(os.environ)
    for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    directory = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="avibe-assistant-trial-")
    menu = []
    try:
        result = await try_command(argv, cwd=directory.name, env=env, message=message, progress=progress,
                                   observe_menu=menu.extend)
    finally:
        with anyio.CancelScope(shield=True):
            await asyncio.to_thread(directory.cleanup)
    return {**asdict(result), "trial_id": _receipts.issue(actor, argv, result, menu)}


async def _frames(argv, message, actor) -> AsyncIterator[bytes]:
    queue = asyncio.Queue()

    def progress(row):
        queue.put_nowait({"type": "progress", **asdict(row)})

    async def run():
        try:
            result = await _result(argv, message, actor, progress)
            queue.put_nowait({"type": "done", "result": result})
        finally:
            queue.put_nowait(None)

    worker = asyncio.create_task(run())
    try:
        while (frame := await queue.get()) is not None:
            yield (json.dumps(frame, separators=(",", ":")) + "\n").encode()
        await worker
    finally:
        if not worker.done():
            worker.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(worker, return_exceptions=True)


class _TrialStream(StreamingResponse):
    """Own the admission slot even if disconnect happens before iterator startup."""

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await self.body_iterator.aclose()
                finally:
                    _slots.release()


def _settings_actor():
    auth = getattr(g, "authorization_context", None)
    if not auth or not auth.can_manage_instance or (auth.is_remote and not auth.subject):
        return None
    return ("remote" if auth.is_remote else "local", auth.instance_id, auth.subject)


async def _bounded_json(request: Request):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        return None, _error("invalid_request", 415)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 65536:
            return None, _error("invalid_request", 413)
        data.extend(chunk)
    try:
        payload = json.loads(data)
    except (UnicodeError, RecursionError, ValueError):
        return None, _error("invalid_request", 400)
    if not isinstance(payload, dict):
        return None, _error("invalid_request", 400)
    return payload, None


def register_assistant_routes(app):
    async def dispatch_settings(request: Request, backend: str | None = None):
        from vibe.configured_assistant_settings import SettingsError, apply_settings
        from vibe import internal_client

        async def handle():
            actor = _settings_actor()
            if actor is None:
                return _error("settings_write_required", 403)
            payload = {}
            if request.method in {"POST", "PATCH"}:
                payload, error = await _bounded_json(request)
                if error is not None:
                    return error
            try:
                changed, response = await asyncio.to_thread(apply_settings, request.method, backend, payload, actor, _receipts)
            except SettingsError as exc:
                return _error(exc.key, exc.status)
            if changed is not None:
                expected = ("absent" if request.method == "DELETE" else
                            "restarted" if response["assistant"]["enabled"] else "disabled")
                try:
                    receipt = await internal_client.reconcile_agent_backends([changed])
                except internal_client.InternalServerUnavailable:
                    receipt = {"status_code": 503, "body": {"error": "backend_ipc_unavailable"}}
                status = receipt.get("status_code")
                body = receipt.get("body")
                body = body if isinstance(body, dict) else {}
                if not (status == 200 and body.get("ok") is True and body.get("backends") == [changed]
                        and body.get("states") == {changed: expected}):
                    key = body.get("error")
                    if key not in ("backend_runtime_unavailable", "backend_reconcile_unacknowledged", "backend_ipc_unavailable"):
                        key = "backend_reconcile_unacknowledged"
                    return JSONResponse({"ok": False, "persisted": True, "id": changed, "error": key},
                                        status_code=503 if status == 503 else 502, headers=_headers)
            return JSONResponse(response, headers=_headers)

        return await app.dispatch_native_request(request, handle, parse_json=False)

    @app.api_route(BASE, methods=["GET", "POST"])
    async def assistant_collection(request: Request):
        return await dispatch_settings(request)

    @app.api_route(BASE + "/{backend}", methods=["PATCH", "DELETE"])
    async def assistant_change(backend: str, request: Request):
        return await dispatch_settings(request, backend)

    @app.post(BASE + "/trial")
    async def assistant_trial(request: Request):
        async def handle():
            actor = _settings_actor()
            if actor is None:
                return _error("settings_write_required", 403)
            payload, error = await _bounded_json(request)
            if error is not None:
                return error
            try:
                if set(payload) != {"command", "message"}:
                    return _error("invalid_request", 400)
                argv = command_arguments(payload["command"])
                message = payload["message"]
                if not isinstance(message, str) or not message.strip() or len(message) > 8192:
                    return _error("invalid_message", 400)
                for part in (*argv, message):
                    part.encode("utf-8", errors="strict")
            except (UnicodeError, RecursionError, json.JSONDecodeError):
                return _error("invalid_request", 400)
            except ValueError:
                return _error("invalid_command", 400)
            if not _slots.acquire(blocking=False):
                return _error("trial_busy", 429)
            accepts = (part.strip().lower() for part in request.headers.get("accept", "").split(","))
            if "application/x-ndjson" in accepts:
                return _TrialStream(_frames(argv, message, actor), media_type="application/x-ndjson", headers=_headers)
            try:
                return JSONResponse(await _result(argv, message, actor), headers=_headers)
            finally:
                _slots.release()

        return await app.dispatch_native_request(request, handle, parse_json=False)
