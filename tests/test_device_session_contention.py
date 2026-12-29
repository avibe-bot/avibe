"""A real SQLite writer must not freeze the managed listener's pairing watch.

Submission uses the peer observed on the real child's authenticated Unix calls;
the observer still delegates every verification to ManagedListeners. WSS PONG
and close frames come from that actual child, never a substituted IPC transport.
"""
from __future__ import annotations

import asyncio
import os
import time
from uuid import uuid4

import aiohttp
import pytest
from sqlalchemy import event, func, select

from storage.db import get_cached_sqlite_engine
from storage.models import device_surface_requests, message_deliveries
from tests.fixtures.voice_codec import voice_codec  # noqa: F401
from tests.test_device_pairing_v2 import Device, _pinned_context
from tests.test_device_session_e2e import _until, device_codec, device_home, device_runtime  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]


async def test_sqlite_contention_keeps_wss_responsive_and_unpair_prevents_late_admission(device_runtime, monkeypatch):
    from avibe_device import v2_service
    from avibe_device.server import AUDIO
    from avibe_device.v2 import Identity, Store

    runtime = device_runtime
    listeners = runtime.controller.device_listeners
    owner = runtime.controller.device_sessions
    root = voicebox_settings.state_dir()
    assert root.is_relative_to(runtime.home)
    await _until(lambda: bool(listeners._launches) and listeners._active is None, "managed startup restore finished")
    launch = await asyncio.to_thread(listeners.ensure, voicebox_settings.DEFAULT_MODEL)
    assert launch.pid != os.getpid() and launch.root == root
    address = v2_service.status(root)["listener"]
    base = f'https://127.0.0.1:{address["port"]}/device/v2'
    board = Device(Identity(root).fingerprint())
    verified_peers = []
    verify = listeners.verify_peer

    def observe_peer(peer):
        actual = verify(peer)
        assert actual == launch
        verified_peers.append(peer)
        return actual

    monkeypatch.setattr(listeners, "verify_peer", observe_peer)
    full_engine = get_cached_sqlite_engine(synchronous_full=True)
    # Warm the real FULL pool before taking the other writer. This case isolates
    # BEGIN IMMEDIATE contention, rather than connection initialization.
    with full_engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
    contending = asyncio.Event()
    loop = asyncio.get_running_loop()

    def observed_begin(conn, cursor, statement, parameters, context, executemany):
        if statement.strip().upper().startswith("BEGIN IMMEDIATE"):
            loop.call_soon_threadsafe(contending.set)

    async with aiohttp.ClientSession(trust_env=False) as client:
        pin = _pinned_context(root)
        async with client.post(base + "/claim", json=board.claim_body(), ssl=pin) as response:
            assert response.status == 200
            claimed = await response.json()
        assert v2_service.bind(root, code=claimed["code"], bot="main")["paired"]
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            await ws.send_json({"type": "hello", "version": 2, "features": {"avibe_voice": 1}, "audio_params": AUDIO})
            hello = await ws.receive_json(timeout=8)
            assert hello["type"] == "hello"
            await ws.send_json({"type": "listen", "state": "detect", "protocol_version": 1,
                                "route_revision": 4, "wakeword_id": "xiaowai-xiaowai", "session_id": hello["session_id"]})
            start = await ws.receive_json(timeout=8)
            assert start["type"] == "listen" and start["state"] == "start"
            await ws.send_json(start)
            [conversation] = owner.conversations.values()
            assert verified_peers and conversation.binding.launch == launch
            peer = verified_peers[-1]
            assert peer.pid == launch.pid
            request_id = str(uuid4())
            blocker = runtime.engine.connect()
            submission = unpair = None
            try:
                blocker.exec_driver_sql("BEGIN IMMEDIATE")
                event.listen(full_engine, "before_cursor_execute", observed_begin)
                submission = asyncio.create_task(owner.submit(
                    peer, conversation, request_id, "This revoked request must not run.",
                    deadline=time.time() + 2,
                ))
                await asyncio.wait_for(contending.wait(), 1)
                # The real child's watch checks Store.active every 250 ms. Give
                # it a tick before checking that its event loop can answer WSS.
                await asyncio.sleep(.35)
                assert not submission.done()
                await ws.ping(b"sqlite-writer-held")
                try:
                    pong = await ws.receive(timeout=.5)
                except asyncio.TimeoutError:
                    pytest.fail("managed WSS stalled while Session admission held the pairing Store behind SQLite")
                assert pong.type == aiohttp.WSMsgType.PONG and pong.data == b"sqlite-writer-held"

                unpair = asyncio.create_task(asyncio.to_thread(Store(root).unpair, conversation.binding.binding_id))
                await asyncio.wait_for(asyncio.shield(unpair), .75)
                # SQLite is still locked: watch must consume the actual Store
                # revocation and close the real WSS before that writer exits.
                closed = await ws.receive(timeout=.75)
                assert closed.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                blocker.rollback()
                with pytest.raises(ValueError, match="device_session_unavailable"):
                    await asyncio.wait_for(asyncio.shield(submission), 2)
            finally:
                if submission is not None and not submission.done():
                    submission.cancel()
                blocker.rollback()
                blocker.close()
                tasks = [task for task in (submission, unpair) if task is not None]
                await asyncio.gather(*tasks, return_exceptions=True)
                if event.contains(full_engine, "before_cursor_execute", observed_begin):
                    event.remove(full_engine, "before_cursor_execute", observed_begin)

    with runtime.engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(device_surface_requests).where(
            device_surface_requests.c.request_id == request_id,
        )) == 0
        assert conn.scalar(select(func.count()).select_from(message_deliveries).where(
            message_deliveries.c.session_id == runtime.session_id,
        )) == 0
    assert not runtime.tool.calls and not runtime.entered.is_set()
    assert runtime.calls == []  # No audio capture or provider was needed for the contention probe.
