"""Real 128-result idle scan: read pool, flock, WSS pong and queued capture."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
import os
import threading
import time
from uuid import uuid4

import aiohttp
import pytest
from sqlalchemy import event

from storage import device_pending
from storage.db import get_cached_sqlite_engine
from tests.test_device_idle_link_e2e import idle_hello, playback, wake, expect_badge
from tests.test_device_host_compatibility import _capture, _pair, _pending_window
from tests.test_device_session_e2e import (  # noqa: F401
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from tests.test_device_session_receipts import ReceiptHarness
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]


async def test_full_real_window_scan_keeps_transport_responsive_and_services_wake(device_runtime, monkeypatch):
    from avibe_device.server import AUDIO
    from avibe_device.v2 import Store

    runtime = device_runtime
    root = voicebox_settings.state_dir()
    owner = runtime.controller.device_sessions
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as first:
            await idle_hello(first)
            [conversation] = owner.conversations.values()
            binding = conversation.binding
        await _until(lambda: not owner.conversations, "first epoch closed")

        def seed():
            # Actual durable reservation/Delivery/Turn writers, no Agent
            # execution or live commit signal. Keep all 128 eligible.
            fixture = SimpleNamespace(engine=runtime.engine, states={})
            store = Store(root)
            for _ in range(128):
                rid = str(uuid4())
                with runtime.engine.connect() as conn, store._locked(), conn.begin():
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
                    fixture.states[rid], created = device_pending.reserve(conn, store, binding, rid, "Fixture question")
                    assert created
                ReceiptHarness.complete(fixture, rid, "A stored result.")
        await asyncio.to_thread(seed)
        assert len(_pending_window(runtime)["requests"]) == 128

        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        entered, release = asyncio.Event(), threading.Event()
        local = threading.local()
        samples, statements = [], []
        actual_scan, actual_lock = device_pending.awaiting_wake, Store._locked
        first_scan = True
        read_engine = get_cached_sqlite_engine(read_only=True)

        @contextmanager
        def observed_lock(self, **kwargs):
            with actual_lock(self, **kwargs):
                start = time.perf_counter()
                local.scanned = False
                local.pause = 0
                try:
                    yield
                finally:
                    if local.scanned:
                        samples.append(("flock", time.perf_counter() - start - local.pause))

        def observed_scan(*args, **kwargs):
            nonlocal first_scan
            assert threading.get_ident() != loop_thread
            local.scanned = True
            if first_scan:
                first_scan = False
                paused = time.perf_counter()
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
                local.pause = time.perf_counter() - paused
            start = time.perf_counter()
            result = actual_scan(*args, **kwargs)
            samples.append(("scan", time.perf_counter() - start))
            return result

        def observed_query(conn, cursor, sql, params, context, executemany):
            if getattr(local, "scanned", False):
                assert threading.get_ident() != loop_thread
                statements.append(sql)

        monkeypatch.setattr(Store, "_locked", observed_lock)
        monkeypatch.setattr(device_pending, "awaiting_wake", observed_scan)
        event.listen(read_engine, "before_cursor_execute", observed_query)
        try:
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
                await ws.send_json({"type": "hello", "version": 2, "features": {"avibe_voice": 1, "avibe_voice_idle": 1}, "audio_params": AUDIO})
                hello = await ws.receive_json(timeout=8)
                assert hello["avibe_voice"]["idle"] == 1
                sid = hello["session_id"]
                await asyncio.wait_for(entered.wait(), 2)
                # Deliberately pause the real read worker while it owns the
                # flock. A real child pong proves its event loop stays free.
                await ws.ping(b"read-worker-held")
                pong = await ws.receive(timeout=1)
                assert pong.type == aiohttp.WSMsgType.PONG and pong.data == b"read-worker-held"
                await wake(ws, sid)
                resume = time.perf_counter()
                release.set()
                start = await ws.receive_json(timeout=8)
                wake_ms = (time.perf_counter() - resume) * 1000
                assert start["type"] == "listen" and start["state"] == "start"
                await _capture(ws, silent=True, start=start)
                await playback(ws)
                await expect_badge(ws, sid, 127)
                assert sum(bool(entry["settled"]) for entry in _pending_window(runtime)["requests"].values()) == 1
                assert not runtime.tool.calls
        finally:
            release.set()
            event.remove(read_engine, "before_cursor_execute", observed_query)
        assert samples and statements
        assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
        print(f"128-result managed read-only sample: {[(name, round(value * 1000, 1)) for name, value in samples]}; "
              f"{len(statements)} statements across sampled selections; wake-to-listen after release {wake_ms:.1f} ms")
