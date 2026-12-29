"""Real 128-result idle scan: read pool, flock, WSS pong and queued capture."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext
from datetime import timedelta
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
from tests.test_device_idle_link_e2e import clocked, expect_badge, idle_hello, playback, wake
from tests.test_device_host_compatibility import _capture, _pair, _pending_window
from tests.test_device_session_e2e import (  # noqa: F401
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from tests.test_device_session_receipts import ReceiptHarness
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]


async def seed_window(client, runtime, texts=("A stored result.",) * 128, *, admission=None):
    from avibe_device.v2 import Store

    root = voicebox_settings.state_dir()
    owner = runtime.controller.device_sessions
    board, base, pin = await _pair(client, root)
    async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as first:
        await idle_hello(first)
        [conversation] = owner.conversations.values()
        binding = conversation.binding
    await _until(lambda: not owner.conversations, "first epoch closed")

    def seed():
        # Actual durable reservation, Delivery and Turn writers. No Agent
        # execution or live commit signal.
        fixture = SimpleNamespace(engine=runtime.engine, states={})
        store = Store(root)
        outputs = []
        for index, text in enumerate(texts):
            rid = str(uuid4())
            with (
                admission(index) if admission else nullcontext(),
                runtime.engine.connect() as conn,
                store._locked(),
                conn.begin(),
            ):
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                fixture.states[rid], created = device_pending.reserve(conn, store, binding, rid, "Fixture question")
                assert created
            outputs.append(ReceiptHarness.complete(fixture, rid, text)["id"])
        return outputs

    outputs = await asyncio.to_thread(seed)
    assert len(_pending_window(runtime)["requests"]) == len(texts)
    return board, base, pin, outputs


async def test_silent_wake_skips_old_queue_head_and_reads_recent_result(device_runtime, monkeypatch):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=0)
    texts = ("The older result is ready.", "The recent result is ready.")

    @contextmanager
    def admission(index):
        clock[0] = completed - timedelta(seconds=(1800, 180)[index])
        try:
            yield
        finally:
            clock[0] = completed

    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin, _ = await seed_window(client, runtime, texts, admission=admission)
        old, recent = _pending_window(runtime)["requests"]
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws, 2)
            await wake(ws, sid)
            await _capture(ws, silent=True)
            await playback(ws)
            await expect_badge(ws, sid, 1)
            entries = _pending_window(runtime)["requests"]
            assert runtime.speech_texts == [texts[1]]
            assert not entries[old]["settled"] and len(entries[recent]["settled"]) == 1
            assert not runtime.tool.calls


async def test_full_real_window_scan_keeps_transport_responsive_and_services_wake(device_runtime, monkeypatch):
    from avibe_device.server import AUDIO
    from avibe_device.v2 import Store

    runtime = device_runtime
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin, _ = await seed_window(client, runtime)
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


async def test_steady_full_window_keeps_alive_without_scanning_then_calibrates_edit(device_runtime, monkeypatch):
    from avibe_device.v2 import Store
    from core.handlers import device_session
    from storage.models import messages

    # Keep the real 5-second wait and 25-second keepalive. Exercise the real
    # low-frequency timer sooner than its production 60s for this fixture.
    monkeypatch.setattr(device_session, "BADGE_CALIBRATION_SECONDS", 30)
    runtime = device_runtime
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin, outputs = await seed_window(client, runtime)
        scan = device_pending.awaiting_wake
        lock = Store._locked
        scans, locks, queries = [], [], []
        loop_thread = threading.get_ident()
        read_engine = get_cached_sqlite_engine(read_only=True)

        def measure_scan(*args, **kwargs):
            assert threading.get_ident() != loop_thread
            scans.append(time.monotonic())
            return scan(*args, **kwargs)

        @contextmanager
        def measure_lock(self, **kwargs):
            with lock(self, **kwargs):
                started = time.perf_counter()
                try:
                    yield
                finally:
                    locks.append(time.perf_counter() - started)

        def observe_sql(conn, cursor, sql, params, context, executemany):
            assert threading.get_ident() != loop_thread
            queries.append(sql)

        monkeypatch.setattr(device_pending, "awaiting_wake", measure_scan)
        monkeypatch.setattr(Store, "_locked", measure_lock)
        event.listen(read_engine, "before_cursor_execute", observe_sql)
        try:
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                sid = await idle_hello(ws, 128)
                assert len(scans) == 1
                del queries[:]
                del locks[:]
                assert await ws.receive_json(timeout=30) == {"type": "link", "state": "alive", "session_id": sid}
                assert len(scans) == 1  # Four or more real idle waits did not scan the 128 rows.
                assert queries and locks
                steady_queries, steady_locks = len(queries), locks[:]
                assert steady_queries < 100
                assert not any("json_extract(metadata_json" in query for query in queries)
                # Simulate a result edited in the transcript, with no idle hook.
                # A link-only revision is no longer news. Calibration finds it.
                with runtime.engine.begin() as conn:
                    conn.execute(messages.update().where(messages.c.id == outputs[0]).values(content_text="https://example.test"))
                await expect_badge(ws, sid, 127)
                assert len(scans) == 2
                assert not any(item["settled"] for item in _pending_window(runtime)["requests"].values())
                print(f"128-entry steady managed window before calibration: {steady_queries} read SQL, "
                      f"{len(steady_locks)} Controller flock acquisitions, "
                      f"{sum(steady_locks)*1000:.1f} ms total, no additional full scan; "
                      f"silent edit projected after {scans[1] - scans[0]:.1f}s")
        finally:
            event.remove(read_engine, "before_cursor_execute", observe_sql)
