"""A start result follows the real child's acceptance, not a successful send.

The child holds a real lease and inherited socket. Codec and network serving are
outside this result contract (covered by the listener integration tests).
"""
from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from tests.fixtures.voice_codec import voice_codec  # noqa: F401
from tests.test_device_listener import hardware, listener_home  # noqa: F401
from tests.test_device_session_e2e import device_home  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", ["none", "parent", "late_commit", "lost_ack", "post_ack_cancel"])
async def test_start_result_requires_child_acceptance(device_home, monkeypatch, delay):
    from avibe_device import v2_service
    from core import voice_codec_runtime
    from core.device_listener import ManagedListeners
    from storage import voice_hardware_setting as intent
    from storage.db import get_cached_sqlite_engine
    from vibe import voicebox_settings as settings

    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        intent.set_enabled(conn, True)
        intent.set_desired_running(conn, settings.DEFAULT_MODEL, True)
    manager = ManagedListeners(engine=engine, timeout=2)
    release = threading.Event()
    verifying = threading.Event()
    children = []
    original = manager._ensure
    original_live = manager._live

    def delayed_verification(*args):
        attempt = manager._slot
        if delay == "post_ack_cancel" and attempt is not None and attempt.commit_sent:
            verifying.set()
            release.wait(5)
        return original_live(*args)

    def delayed_return(*args, **kwargs):
        result = original(*args, **kwargs)
        if delay == "parent":
            release.wait(5)
        return result

    def launch(root, *, startup_fd, deadline, **kwargs):
        code = textwrap.dedent("""
            import sys,time
            from pathlib import Path
            from types import SimpleNamespace
            from avibe_device import lifecycle, v2_server
            root, fd, deadline, delay = sys.argv[1:]
            gate = v2_server.ManagedStartup(int(fd), float(deadline))
            gate.wait_start()
            original = gate.socket
            class Delayed:
                def __getattr__(self, name):
                    return getattr(original, name)
                def recv(self, *args):
                    data = original.recv(*args)
                    if data == b"C" and delay == "late_commit":
                        time.sleep(max(0, float(deadline) - time.monotonic() + .1))
                    return data
                def send(self, data):
                    if data == b"A" and delay == "lost_ack":
                        # Explicit channel fault: the parent never receives A.
                        return len(data)
                    return original.send(data)
            gate.socket = Delayed()
            lease = lifecycle.claim(SimpleNamespace(root=Path(root)))
            owner = lifecycle.register(lease)
            gate.prepared.set()
            v2_server._write_listener(Path(root), "127.0.0.1", 9999, owner)
            if gate.committed.wait(4):
                sys.stdin.readline()
        """)
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(root), str(startup_fd), str(deadline), delay],
            pass_fds=(startup_fd,), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        children.append(child)
        return child

    monkeypatch.setattr(manager, "_ensure", delayed_return)
    monkeypatch.setattr(manager, "_live", delayed_verification)
    monkeypatch.setattr(v2_service, "launch", launch)
    monkeypatch.setattr(settings, "lan_address", lambda: "127.0.0.1")
    monkeypatch.setattr(voice_codec_runtime, "bundled_library", lambda: Path.home())
    try:
        if delay == "post_ack_cancel":
            task = asyncio.create_task(manager.ensure_async(settings.DEFAULT_MODEL))
            async with asyncio.timeout(3):
                while not verifying.is_set():
                    await asyncio.sleep(.01)
            assert not manager._launches
            started = time.monotonic()
            for _ in range(3):
                task.cancel()
                await asyncio.sleep(.01)
            await asyncio.wait_for(manager.aclose(), .8)
            assert time.monotonic() - started < 1
            async with asyncio.timeout(1):
                while children[0].poll() is None:
                    await asyncio.sleep(.01)
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            async with asyncio.timeout(1):
                while manager._slot is not None:
                    await asyncio.sleep(.01)
            assert not manager._launches
        elif delay in {"late_commit", "lost_ack"}:
            with pytest.raises(settings.VoiceboxError, match="listener_unconfirmed"):
                await asyncio.wait_for(manager.ensure_async(settings.DEFAULT_MODEL), 3)
            async with asyncio.timeout(2):
                while children[0].poll() is None or manager._slot is not None:
                    await asyncio.sleep(.01)
            assert not manager._launches
        else:
            launch_result = await asyncio.wait_for(manager.ensure_async(settings.DEFAULT_MODEL), 3)
            assert manager._live(launch_result, children[0])
            if delay == "parent":
                assert manager._slot is not None
            await manager.aclose()
            assert children[0].poll() is None
    finally:
        release.set()
        await manager.aclose()
        for child in children:
            ManagedListeners._end_child(child)
            child.communicate(timeout=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True])
async def test_truncated_wal_keeps_enabled_start_reachable(hardware, startup):
    """A real healthy zero-byte WAL must not disable Settings or startup restore."""
    from core.device_listener import _Attempt

    with hardware.engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    wal = Path(str(hardware.engine.url.database) + "-wal")
    assert wal.exists() and wal.stat().st_size == 0
    assert hardware.manager._read_intent(
        hardware.model, _Attempt(time.monotonic() + 2),
    ) == (True, True)
    launch = await hardware.manager.ensure_async(hardware.model, startup=startup)
    assert hardware.manager._live(launch, hardware.children[0])
    await hardware.manager.aclose()


@pytest.mark.asyncio
async def test_shared_checkout_yields_to_ui_lock_then_reads_its_off_intent(hardware):
    """A UI writer waiting for the last connection cannot deadlock with restore."""
    from sqlalchemy import create_engine, event
    from core.device_listener import ManagedListeners, voicebox_change_lock
    from storage import voice_hardware_setting as intent
    from vibe.voicebox_settings import VoiceboxError

    engine = create_engine(hardware.engine.url, pool_size=1, max_overflow=0, pool_timeout=2)
    manager = ManagedListeners(engine=engine, timeout=3)
    ui_locked, restore_checked_out = threading.Event(), threading.Event()
    errors = []
    count = 0

    @event.listens_for(engine, "checkout")
    def checked_out(*_):
        nonlocal count
        if threading.current_thread().name.startswith("device-lifecycle"):
            count += 1
            if count == 2:
                restore_checked_out.set()

    def turn_off():
        try:
            with voicebox_change_lock():
                ui_locked.set()
                assert restore_checked_out.wait(3)
                with engine.begin() as conn:
                    intent.set_enabled(conn, False)
        except BaseException as error:
            errors.append(error)

    writer = threading.Thread(target=turn_off, daemon=True)
    writer.start()
    try:
        async with asyncio.timeout(1):
            while not ui_locked.is_set():
                await asyncio.sleep(.01)
        with pytest.raises(VoiceboxError, match="voice_hardware_off"):
            await asyncio.wait_for(manager.ensure_async(hardware.model, startup=True), 4)
        async with asyncio.timeout(1):
            while writer.is_alive():
                await asyncio.sleep(.01)
        assert not errors and not writer.is_alive()
        assert not hardware.children and not manager._launches
        assert engine.pool.checkedout() == 0
    finally:
        restore_checked_out.set()
        await manager.aclose()
        writer.join(timeout=3)
        engine.dispose()


@pytest.mark.asyncio
async def test_plugin_work_holds_no_shared_intent_connection(hardware, monkeypatch):
    from avibe_device import v2_service

    status, launch = v2_service.status, v2_service.launch
    observed = []

    def checked_status(*args, **kwargs):
        observed.append("status")
        assert hardware.engine.pool.checkedout() == 0
        return status(*args, **kwargs)

    def checked_launch(*args, **kwargs):
        observed.append("launch")
        assert hardware.engine.pool.checkedout() == 0
        return launch(*args, **kwargs)

    monkeypatch.setattr(v2_service, "status", checked_status)
    monkeypatch.setattr(v2_service, "launch", checked_launch)
    await hardware.manager.ensure_async(hardware.model)
    assert "status" in observed and "launch" in observed
    await hardware.manager.aclose()
