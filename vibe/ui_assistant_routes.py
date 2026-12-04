"""Settings-authorized ACP trial. No route here installs or authenticates a peer."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict

import anyio
from fastapi import Request
from starlette.responses import JSONResponse, StreamingResponse

from modules.agents.acp.trial import TrialProgress, try_command
from vibe.assistant_settings import TrialReceipts, command_arguments
from vibe.desktop_backends import safe_process_environment
from vibe.ui_compat import g

BASE = "/api/settings/assistants"
_receipts = TrialReceipts()
_slots = threading.BoundedSemaphore(4)
_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _error(key: str, status: int):
    return JSONResponse({"ok": False, "error": key}, status_code=status, headers=_headers)


async def _result(argv, message, actor, progress: Callable[[TrialProgress], None] | None = None):
    # Only the trial working directory is disposable; native login configuration
    # stays discoverable at the user's normal platform/XDG paths.
    env = safe_process_environment(os.environ)
    for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    directory = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="avibe-assistant-trial-")
    try:
        result = await try_command(argv, cwd=directory.name, env=env, message=message, progress=progress)
    finally:
        with anyio.CancelScope(shield=True):
            await asyncio.to_thread(directory.cleanup)
    return {**asdict(result), "trial_id": _receipts.issue(actor, argv, result)}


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


def register_assistant_routes(app):
    @app.post(BASE + "/trial")
    async def assistant_trial(request: Request):
        async def handle():
            auth = getattr(g, "authorization_context", None)
            if not auth or not auth.can_manage_instance or (auth.is_remote and not auth.subject):
                return _error("settings_write_required", 403)
            if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
                return _error("invalid_request", 415)
            data = bytearray()
            async for chunk in request.stream():
                if len(data) + len(chunk) > 65536:
                    return _error("invalid_request", 413)
                data.extend(chunk)
            try:
                payload = json.loads(data)
                if not isinstance(payload, dict) or set(payload) != {"command", "message"}:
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
            actor = ("remote" if auth.is_remote else "local", auth.instance_id, auth.subject)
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
