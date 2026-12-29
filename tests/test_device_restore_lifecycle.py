"""Optional hardware recovery cannot delay IPC or outlive its Controller.

The prior restore ran before uvicorn and queued unbounded flock workers. Actual
process-held locks exercise these boundaries; only the codec is a test fixture.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx
import pytest

from tests.fixtures.voice_codec import voice_codec  # noqa: F401
from tests.test_device_listener import hardware, listener_home  # noqa: F401
from tests.test_device_session_e2e import device_home  # noqa: F401

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX lifecycle integration")


@contextmanager
def held_lock(path):
    """A separate actual process owns the flock until the pipe is closed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    child = subprocess.Popen(
        [sys.executable, "-c", "import fcntl,os,sys\n"
         "with open(sys.argv[1], 'a') as lock:\n"
         " os.fchmod(lock.fileno(), 0o600)\n"
         " fcntl.flock(lock, fcntl.LOCK_EX)\n"
         " print('locked', flush=True)\n"
         " sys.stdin.read()\n", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout.readline().strip() == "locked"
        yield child
    finally:
        child.communicate(timeout=5)


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.01)


def delay_child_codec(marker):
    # Extend only the fixture's own child startup file. The real verified
    # resolver still runs if released; this hook delays it without accepting
    # a different library or changing signature/manifest verification.
    startup = next(Path(path) / "sitecustomize.py" for path in os.environ["PYTHONPATH"].split(os.pathsep)
                   if (Path(path) / "voice-codec-test.json").is_file())
    with startup.open("a") as stream:
        stream.write(
            "\nfrom core import voice_codec_runtime as _codec\n"
            "import time as _time\n"
            "_verified = _codec.verified_library\n"
            "def _slow_verified():\n"
            f" pathlib.Path({str(marker)!r}).touch()\n"
            " _time.sleep(30)\n"
            " return _verified()\n"
            "_codec.verified_library = _slow_verified\n"
        )


def controller_double():
    from config.v2_config import V2Config
    from tests.test_internal_server import _build_controller_double

    controller = _build_controller_double()
    controller.config = V2Config.default()
    controller._delivery_recovery_complete = None
    controller._loop_watchdog = None
    controller._internal_server_listening = asyncio.Event()
    return controller


@pytest.mark.asyncio
async def test_ipc_serves_while_restore_waits_and_shutdown_joins_worker(device_home):
    from config.paths import get_state_dir
    from core import internal_server
    from storage import voice_hardware_setting as intent
    from storage.db import get_cached_sqlite_engine
    from vibe.voicebox_settings import DEFAULT_MODEL, state_dir

    with get_cached_sqlite_engine().begin() as conn:
        intent.set_enabled(conn, True)
        intent.set_desired_running(conn, DEFAULT_MODEL, True)
    controller = controller_double()
    task = None
    try:
        with held_lock(get_state_dir() / "voicebox-change.lock"):
            task = asyncio.create_task(internal_server.serve(controller, socket_path=device_home / "ipc.sock"))
            await asyncio.wait_for(controller._internal_server_listening.wait(), 1.5)
            async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(device_home / "ipc.sock")),
                                        base_url="http://localhost", timeout=1) as client:
                assert (await client.get("/internal/health")).status_code == 200
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 1.5)
            assert not (state_dir() / "listener.json").exists()
        # Releasing the former blocker must not let an abandoned worker spawn.
        await asyncio.sleep(.1)
        assert not (state_dir() / "serve.lock").exists()
    finally:
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
@pytest.mark.parametrize("lock_name", ["voicebox-change.lock", "v2.lock"])
async def test_async_contention_and_cancellation_do_not_queue_workers(hardware, monkeypatch, lock_name):
    from config.paths import get_state_dir
    from vibe.voicebox_settings import VoiceboxError

    manager = hardware.manager
    calls = []
    original = asyncio.to_thread

    def counted(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", counted)
    path = get_state_dir() / lock_name if lock_name == "voicebox-change.lock" else hardware.root / lock_name
    with held_lock(path):
        first = asyncio.create_task(manager.ensure_async(hardware.model))
        await until(lambda: bool(calls))
        for _ in range(20):
            with pytest.raises(VoiceboxError, match="busy"):
                await manager.ensure_async(hardware.model)
        assert len(calls) == 1
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 1)
        await asyncio.wait_for(manager.aclose(), 1)
    assert not hardware.children
    assert not manager._launches
    with pytest.raises(VoiceboxError, match="listener_cancelled"):
        await manager.ensure_async(hardware.model)


@pytest.mark.asyncio
@pytest.mark.parametrize("lock_name", ["voicebox-change.lock", "v2.lock"])
async def test_one_deadline_bounds_lock_wait_and_preserves_intent(hardware, lock_name):
    from config.paths import get_state_dir
    from tests.test_device_listener import _intent
    from vibe.voicebox_settings import VoiceboxError

    hardware.manager.timeout = .15
    path = get_state_dir() / lock_name if lock_name == "voicebox-change.lock" else hardware.root / lock_name
    with held_lock(path):
        started = time.monotonic()
        with pytest.raises(VoiceboxError, match="listener_failed"):
            await hardware.manager.ensure_async(hardware.model, startup=True)
        assert time.monotonic() - started < 1
    assert not hardware.children and _intent(hardware) is True
    await hardware.manager.aclose()


@pytest.mark.asyncio
async def test_normal_restore_registers_own_child_and_close_preserves_detached_child(hardware):
    from core.control_ipc import unix_peer_identity
    import socket

    manager = hardware.manager
    launch = await manager.ensure_async(hardware.model, startup=True)
    assert launch.pid == hardware.children[0].pid
    assert await manager.ensure_async(hardware.model) is launch
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(str(hardware.root / "control.sock"))
        assert manager.verify_peer(unix_peer_identity(client)) == launch
    await manager.aclose()
    assert hardware.children[0].poll() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("codec_state", ["normal", "slow", "slow_timeout", "broken"])
async def test_actual_ipc_restore_owns_codec_readiness_and_failure_cleanup(
    device_home, voice_codec, monkeypatch, codec_state,
):
    """Actual CLI codec initialization can succeed, fail or stall without blocking IPC."""
    import socket
    from avibe_device import v2_service
    from avibe_device.v2_server import verified_listener
    from core import internal_server, voice_codec_runtime
    from core.device_listener import ManagedListeners
    from storage import voice_hardware_setting as intent
    from storage.db import get_cached_sqlite_engine
    from vibe import voicebox_settings as settings

    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        intent.set_enabled(conn, True)
        intent.set_desired_running(conn, settings.DEFAULT_MODEL, True)
    monkeypatch.setattr(settings, "lan_address", lambda: "127.0.0.1")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        monkeypatch.setattr(settings, "LISTENER_PORT", probe.getsockname()[1])

    def parent_probe_forbidden():
        pytest.fail("Controller ran the blocking codec status probe")

    monkeypatch.setattr(voice_codec_runtime, "status", parent_probe_forbidden)
    marker = device_home / "codec-entered"
    if codec_state.startswith("slow"):
        delay_child_codec(marker)
    elif codec_state == "broken":
        assert voice_codec.is_relative_to(device_home)
        voice_codec.unlink()  # The real resolver must reject the missing installed library.

    children = []
    original = v2_service.launch

    def record(*args, **kwargs):
        child = original(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(v2_service, "launch", record)
    if codec_state == "slow_timeout":
        from core import device_listener
        monkeypatch.setattr(device_listener, "ManagedListeners", lambda: ManagedListeners(timeout=.8))
    controller = controller_double()
    task = asyncio.create_task(internal_server.serve(controller, socket_path=device_home / "ipc.sock"))
    try:
        await asyncio.wait_for(controller._internal_server_listening.wait(), 1.5)
        await until(lambda: bool(children))
        if codec_state.startswith("slow"):
            await until(marker.exists)
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(device_home / "ipc.sock")),
                                    base_url="http://localhost", timeout=1) as client:
            assert (await client.get("/internal/health")).status_code == 200
        manager = controller.device_listeners
        if codec_state == "normal":
            await until(lambda: bool(manager._launches))
            launch = manager._launches[settings.DEFAULT_MODEL][0]
            assert launch.pid == children[0].pid
            assert verified_listener(settings.state_dir())["pid"] == launch.pid
        elif codec_state in {"broken", "slow_timeout"}:
            await until(lambda: manager._active is None)
            assert not manager._launches and children[0].poll() is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 2.5)
        assert manager._active is None
        if codec_state == "normal":
            assert children[0].poll() is None  # Completed launches remain detached for downgrade.
        else:
            assert children[0].poll() is not None
            assert verified_listener(settings.state_dir()) is None
            assert not manager._launches
        with engine.connect() as conn:
            assert intent.desired_running(conn, settings.DEFAULT_MODEL) is True
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        for child in children:
            ManagedListeners._end_child(child)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_legacy_lifecycle_lock_is_bounded_without_signalling_its_holder(hardware, cancel):
    from avibe_device import v2_service
    from tests.test_device_listener import _intent
    from vibe.voicebox_settings import VoiceboxError

    await asyncio.to_thread(v2_service.start, hardware.root, bind="127.0.0.1", port=hardware.port)
    old = hardware.children[0]
    hardware.manager.timeout = 5 if cancel else .15
    with held_lock(hardware.root / "lifecycle.lock"):
        task = asyncio.create_task(hardware.manager.ensure_async(hardware.model, startup=True))
        if cancel:
            await until(lambda: hardware.manager._active is not None)
            await asyncio.sleep(.05)
            await asyncio.wait_for(hardware.manager.aclose(), 1)
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(VoiceboxError, match="listener_failed"):
                await asyncio.wait_for(task, 1)
    assert old.poll() is None and len(hardware.children) == 1
    assert not hardware.manager._launches
    assert _intent(hardware) is True


@pytest.mark.asyncio
async def test_contested_diagnostic_log_cannot_hide_the_owned_child(hardware):
    """A managed launch must return its Popen even while another process logs."""
    from vibe.voicebox_settings import VoiceboxError

    hardware.manager.timeout = .15
    task = None
    try:
        with held_lock(hardware.root / "plugin.log"):
            task = asyncio.create_task(hardware.manager.ensure_async(hardware.model))
            done, _ = await asyncio.wait({task}, timeout=2.5)
            assert done, "diagnostic flock hid Popen from the lifecycle cancellation owner"
            with pytest.raises(VoiceboxError, match="listener_failed"):
                await task
            assert hardware.children and all(child.poll() is not None for child in hardware.children)
        assert not hardware.manager._launches
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await hardware.manager.aclose()


@pytest.mark.asyncio
async def test_optional_intent_read_does_not_wait_out_sqlite_writer(hardware):
    """An actual exclusive writer cannot strand the lifecycle worker at intent read."""
    from tests.test_device_listener import _intent
    from vibe.voicebox_settings import VoiceboxError

    writer = subprocess.Popen(
        [sys.executable, "-c", "import sqlite3,sys\n"
         "db=sqlite3.connect(sys.argv[1])\n"
         "db.execute('BEGIN EXCLUSIVE')\n"
         "print('locked', flush=True)\n"
         "sys.stdin.read()\n"
         "db.rollback()\n", str(hardware.home / "intent.db")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert writer.stdout.readline().strip() == "locked"
        hardware.manager.timeout = .2
        with pytest.raises(VoiceboxError, match="busy"):
            await asyncio.wait_for(hardware.manager.ensure_async(hardware.model), 1)
        assert not hardware.children
        await asyncio.wait_for(hardware.manager.aclose(), 1)
    finally:
        writer.communicate(timeout=5)
    assert _intent(hardware) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_close_joins_registration_race_and_retires_only_new_child(hardware, monkeypatch, synchronous):
    """Shutdown racing worker completion still owns and retires that real Popen."""
    import threading
    from vibe.voicebox_settings import VoiceboxError

    manager = hardware.manager
    registered, release = threading.Event(), threading.Event()
    original = manager._ensure

    def pause_return(*args, **kwargs):
        result = original(*args, **kwargs)
        registered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(manager, "_ensure", pause_return)
    operation = asyncio.to_thread(manager.ensure, hardware.model) if synchronous else manager.ensure_async(hardware.model)
    task = asyncio.create_task(operation)
    closed = None
    try:
        await until(registered.is_set)
        assert manager._launches[hardware.model][0].pid == hardware.children[0].pid
        closed = asyncio.create_task(manager.aclose())
        await until(lambda: manager._active.cancelled.is_set())
        release.set()
        with pytest.raises(VoiceboxError if synchronous else asyncio.CancelledError):
            await task
        await asyncio.wait_for(closed, 2.5)
        assert hardware.children[0].poll() is not None
        assert not manager._launches and manager._active is None
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        if closed is not None:
            await closed


@pytest.mark.asyncio
async def test_lock_wait_and_real_child_readiness_share_one_total_budget(hardware):
    """Readiness must use what remains after waiting for the instance lock."""
    from config.paths import get_state_dir
    from vibe.voicebox_settings import VoiceboxError

    marker = hardware.home / "codec-entered"
    delay_child_codec(marker)
    hardware.manager.timeout = 1.5
    task = None
    try:
        with held_lock(get_state_dir() / "voicebox-change.lock"):
            started = time.monotonic()
            task = asyncio.create_task(hardware.manager.ensure_async(hardware.model))
            await asyncio.sleep(.9)
        with pytest.raises(VoiceboxError, match="listener_failed"):
            await task
        # Restarting the timeout after launch takes at least 2.4 seconds. Allow
        # scheduling slack, while proving the real child reached delayed Codec.
        assert marker.exists() and hardware.children
        assert time.monotonic() - started < 2.1
        assert all(child.poll() is not None for child in hardware.children)
        assert not hardware.manager._launches
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await hardware.manager.aclose()
