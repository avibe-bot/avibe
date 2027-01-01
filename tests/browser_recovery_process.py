"""Isolated controller process for browser recovery acceptance.

Only the backend model and remote account service are synthetic. The process
uses the normal Turn recovery, browser IPC, and migrated instance SQLite.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time

from fastapi import FastAPI
import httpx
import uvicorn

from config.paths import get_sqlite_state_path
from config.v2_config import V2Config
from core import device_channel_release
from core.browser_channel_ipc import register_browser_channel_ipc
from core.caller_context import CallerContext
from core.handlers import devices
from core.internal_server import _bounded_json_object
from core.session_turns import DeliveryRequest, SessionTurnManager
from storage import browser_handover_grants, message_deliveries, messages_service
from storage.db import create_sqlite_engine
from storage.models import agent_sessions
from sqlalchemy import select
from tests.test_internal_server import _bind_test_native_start
from tests.test_session_delivery_fsm import _Controller, _context
from vibe import browser_channel_identity, internal_client, remote_access


class RestartableBrowserController:
    def __init__(self, session_id, claims, test_root, *, instance_setting=False):
        self.session_id = session_id
        self.claims = claims
        self.test_root = test_root
        self.instance_setting = instance_setting
        self.directory = TemporaryDirectory(prefix="b5713-ipc-")
        self.path = Path(self.directory.name) / "c.sock"
        self.process = None

    def start(self, *, defer_rerun=False):
        assert self.process is None
        self.process = subprocess.Popen([
            sys.executable, "-m", __name__, str(self.path), self.session_id, str(self.test_root),
        ], stdin=subprocess.PIPE, text=True)
        with self.process.stdin:
            json.dump({
                **{name: self.claims[name] for name in ("sub", "instance_id", "binding_id", "key_version")},
                "defer_rerun": defer_rerun,
                "instance_setting": self.instance_setting,
            }, self.process.stdin)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            assert self.process.poll() is None, "Controller exited during startup"
            if self.path.exists():
                return
            time.sleep(0.02)
        raise TimeoutError("The isolated controller did not publish its socket")

    def stop(self):
        if self.process is not None:
            self.process.kill()
            self.process.wait(timeout=5)
            self.process = None
        self.path.unlink(missing_ok=True)

    def close(self):
        self.stop()
        self.directory.cleanup()

    async def control(self, **data):
        async with self._client() as client:
            return (await client.post("/fixture", json=data)).raise_for_status().json()

    async def request(self, operation, data, *, generation=None):
        async with self._client() as client:
            reply = await client.post(f"/internal/browser-channel/{operation}", json=data,
                                      headers=self._browser_headers(generation))
            return internal_client._browser_channel_response(reply, SimpleNamespace(descriptor=None))

    async def events(self, ticket, *, generation=None):
        async with self._client() as client:
            async with client.stream("POST", "/internal/browser-channel/connection", json={"ticket": ticket},
                                     headers=self._browser_headers(generation), timeout=None) as reply:
                async for line in reply.aiter_lines():
                    yield json.loads(line)

    def _browser_headers(self, generation):
        return internal_client._browser_generation_headers({}, generation)

    async def health(self):
        async with self._client() as client:
            return (await client.get("/fixture/browser-health")).raise_for_status().json()

    def _client(self):
        if sys.platform == "win32":
            return httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(), base_url=f"http://127.0.0.1:{self.path.read_text()}", timeout=25,
            )
        return httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(self.path)), base_url="http://controller", timeout=25,
        )


def serve(app, path):
    """On a Unix socket; on Windows, which has none in asyncio, on a loopback port whose number stands in the same file."""
    options = {"access_log": False, "log_level": "error"}
    if sys.platform != "win32":
        uvicorn.run(app, uds=path, **options)
        return

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            written = Path(f"{path}.new")
            written.write_text(str(listener.getsockname()[1]))
            written.replace(path)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        Server(uvicorn.Config(app, **options)).run(sockets=[listener])


def child(path, session_id, test_root, claims):
    # pytest's state root and the socket's temp directory can be siblings.
    state_root = Path(os.environ["AVIBE_HOME"]).resolve()
    assert state_root == Path(test_root).resolve() and state_root != Path.home().resolve()
    assert not device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL
    if claims["instance_setting"]:
        from vibe.runtime import acquire_service_instance_lock

        acquire_service_instance_lock()
        device_channel_release.configure_browser_channel_at_startup()
        generation = device_channel_release.start_browser_controller()
        assert generation is not None
    else:
        device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL = True
        generation = True
    browser_channel_identity._KEY_VERSION = claims["key_version"]
    cloud = V2Config.load().remote_access.vibe_cloud
    assert cloud.instance_id == claims["instance_id"] and cloud.backend_url == "https://backend.test"
    devices.live_owner = lambda _: {"id": cloud.instance_id, "owner_subject": "owner"}

    def authority(_config, method, suffix, body, *, timeout):
        assert (method, suffix) == ("POST", "browser-link/authorization")
        assert body["sub"] == claims["sub"] and body["binding_id"] == claims["binding_id"]
        organization = cloud.instance_kind == "organization"
        return {
            **body, "instance_kind": cloud.instance_kind, "vibe_instance_id": cloud.instance_id,
            "email": "linked@example.test", "vibe_instance_role": "member", "vibe_authorization_revision": 4,
            "vibe_instance_access_source": "organization_group" if organization else "email",
            **({"vibe_organization_id": "fixture-org", "vibe_organization_member_id": "fixture-member",
                "vibe_organization_role": "member", "vibe_group_ids": ["fixture-group"]} if organization else {}),
        }

    remote_access._device_json_request = authority
    engine = create_sqlite_engine(get_sqlite_state_path())
    actor = {
        "sub": claims["sub"], "vibe_instance_id": claims["instance_id"], "email": "linked@example.test",
        "vibe_instance_role": "member", "vibe_instance_kind": cloud.instance_kind,
        "vibe_instance_access_source": "organization_group" if cloud.instance_kind == "organization" else "email",
        "authorization_expires_at": int(time.time() + 120),
    }
    if cloud.instance_kind == "organization":
        actor.update(vibe_organization_id="fixture-org", vibe_organization_member_id="fixture-member",
                     vibe_organization_role="member", vibe_group_ids=["fixture-group"])
    controller = _Controller()

    def context(sid):
        ctx = _context(sid)
        ctx.user_id = f"remote:{claims['sub']}"
        ctx.platform_specific["message_metadata"] = {"resource_user_context": actor}
        with engine.connect() as db:
            ctx.platform_specific["agent_session_target"]["agent_backend"] = db.scalar(
                select(agent_sessions.c.agent_backend).where(agent_sessions.c.id == sid)
            )
        return ctx

    controller.resolve_agent_for_context = lambda ctx: ctx.platform_specific["agent_session_target"]["agent_backend"]
    manager = SessionTurnManager(controller, build_context=context)
    manager._engine = engine
    started = []
    rerun_gate = asyncio.Event()

    async def run(sid, ctx, text, **kwargs):
        # Keep a synthetic backend execution alive for the real browser IPC.
        if claims["defer_rerun"] and ctx.platform_specific.get("vibey_resume"):
            await rerun_gate.wait()
        turn_id = kwargs["logical_turn_id"]
        ctx.platform_specific["turn_token"] = turn_id
        ctx.platform_specific["message_metadata"] = {"resource_user_context": actor}
        _bind_test_native_start(engine, ctx)
        manager.in_flight[sid] = SimpleNamespace(
            task=asyncio.create_task(asyncio.Event().wait()), context=ctx, logical_turn_id=turn_id,
            finishing=False, cancel_settled_by=None,
        )
        started.append({"turn_id": turn_id, "resumed": bool(ctx.platform_specific.get("vibey_resume"))})
        with engine.connect() as db:
            receipts = message_deliveries.initial_deliveries_for_turn(db, turn_id)
        await manager.browser_channel.resume_reply(sid, turn_id, role="initial", delivery_ids=tuple(r["id"] for r in receipts))

    manager._run = run
    manager._active_identity = lambda *_: None

    @asynccontextmanager
    async def lifespan(_app):
        if claims["defer_rerun"]:
            recovery = asyncio.create_task(manager.recover_durable_delivery_state(session_id, service_restart=True))
            try:
                yield
            finally:
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
            return
        await manager.recover_durable_delivery_state(session_id, service_restart=True)
        yield

    app = FastAPI(lifespan=lifespan)
    register_browser_channel_ipc(app, manager, _bounded_json_object, generation=generation)

    @app.get("/fixture/browser-health")
    async def browser_health():
        return {
            "browser_account_loaded_generation": device_channel_release.decision_id(generation),
            "browser_account_controller_generation": device_channel_release.controller_number(generation),
            "browser_account_controller_id": device_channel_release.controller_incarnation(generation),
            "browser_account_channel_active": device_channel_release.browser_account_channel_available(generation=generation),
        }

    @app.post("/fixture")
    async def inspect(data: dict):
        service = manager.browser_channel
        if data.get("release_rerun"):
            rerun_gate.set()
        if "reply" in data:
            await manager.deliver(DeliveryRequest(
                session_id=session_id, priority="p3", content="Continue the synthetic browser task.",
                author_id=f"remote:{claims['sub']}", metadata={"resource_user_context": actor},
            ), context=context(session_id))
        if data.get("create"):
            device_id, = service._by_device
            turn_id = manager.in_flight[session_id].logical_turn_id
            caller = CallerContext(session_id, turn_id=turn_id, is_remote=True, resource_user_context=actor)
            return await service.create(caller, device_id)
        if data.get("wait"):
            turn_id = manager.in_flight[session_id].logical_turn_id
            caller = CallerContext(session_id, turn_id=turn_id, is_remote=True, resource_user_context=actor)
            await service.wait_for_user(caller, data["wait"])
        with engine.connect() as db:
            grants = browser_handover_grants.active_for_session(db, session_id)
            messages = messages_service.list_session_messages(db, session_id=session_id)["messages"]
        return {"pid": os.getpid(), "started": started, "connections": len(service._by_device),
                "grants": [{"id": row["id"], "owner": row["owner_turn_id"], "waiting": row["wait_started_at"] is not None}
                           for row in grants],
                "attached": [connection.recovered_hold_id for connection in service._by_device.values()
                             if connection.recovered_hold_id is not None],
                "verified": [connection.verified_hold_id for connection in service._by_device.values()
                             if connection.verified_hold_id is not None],
                "notices": [row["text"] for row in messages if row["type"] == "notify"]}

    serve(app, path)


if __name__ == "__main__":
    child(*sys.argv[1:], json.load(sys.stdin))
