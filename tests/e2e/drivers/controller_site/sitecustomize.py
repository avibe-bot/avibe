"""Scope the hermetic controller's native-CLI inventory to the processes its harness started.

Native credential migration refuses while a native CLI of the same user runs
(``core.backend_restart.native_cli_processes``). A developer's machine runs
real Claude, Codex and OpenCode processes, so the unscoped scan would refuse
every migration scenario there. Only that scan is scoped, to the descendants
of the pytest process that launched this controller: Avibe-owned runtimes and
anything a scenario starts itself stay visible, so "native busy" stays
testable. Nothing else's view of the process table changes.

``AVIBE_E2E_GATEWAY_LOG`` names a file that then gets one JSON line for each
model request a program sends to the Model Hub gateway, as the gateway answered
it: programs repeat a request by themselves, and only the gateway sees that.

This module runs before the controller's own directory is on ``sys.path``, so
it must not import Avibe code.
"""

import json
import os
import sys
import time

_SCANNER = "core.backend_restart"


def _scope_native_inventory_to_harness() -> None:
    import psutil

    harness = os.getppid()
    process_iter = psutil.process_iter

    def scoped(*args, **kwargs):
        processes = process_iter(*args, **kwargs)
        if sys._getframe(1).f_globals.get("__name__") != _SCANNER:
            return processes
        owned = {child.pid for child in psutil.Process(harness).children(recursive=True)}
        return (process for process in processes if process.pid in owned)

    scoped.cache_clear = process_iter.cache_clear
    psutil.process_iter = scoped


_scope_native_inventory_to_harness()


def _log_gateway_requests(path: str) -> None:
    from aiohttp import web

    handle = web.Application._handle

    async def logged(self, request):
        backend, _, endpoint = request.path.lstrip("/").partition("/")
        if request.method != "POST" or backend not in {"claude", "codex", "opencode", "vibey"}:
            return await handle(self, request)
        at, status = time.time(), None
        try:
            # Before the answer: the gateway frees the body once it has read it. aiohttp keeps it for the gateway.
            # OpenCode also asks for a title of the chat: a request of its own, not the person's.
            title = b"You are a title generator" in await request.read()
        except web.HTTPException:
            title = False
        try:
            response = await handle(self, request)
            status = response.status
            return response
        finally:
            with open(path, "a", encoding="utf-8") as log:
                log.write(json.dumps({"at": at, "ended": time.time(), "backend": backend, "endpoint": endpoint,
                                      "status": status, "title": title}) + "\n")

    web.Application._handle = logged


if os.environ.get("AVIBE_E2E_GATEWAY_LOG"):
    _log_gateway_requests(os.environ["AVIBE_E2E_GATEWAY_LOG"])
