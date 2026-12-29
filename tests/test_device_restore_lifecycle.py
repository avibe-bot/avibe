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
    original = manager._pool.submit

    def counted(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(manager._pool, "submit", counted)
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
@pytest.mark.parametrize("codec_state", ["normal", "legacy", "slow", "slow_timeout", "broken"])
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
        if codec_state != "legacy":
            intent.set_desired_running(conn, settings.DEFAULT_MODEL, True)
    if codec_state == "legacy":
        from tests.test_device_listener import _pair
        _pair(settings.state_dir())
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
        if codec_state in {"normal", "legacy"}:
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
        if codec_state in {"normal", "legacy"}:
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
async def test_close_revokes_authority_but_preserves_committed_detached_child(hardware, monkeypatch):
    """Once commit detached a child, later shutdown only revokes host authority."""
    import threading

    manager = hardware.manager
    registered, release = threading.Event(), threading.Event()
    original = manager._ensure

    def pause_return(*args, **kwargs):
        result = original(*args, **kwargs)
        registered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(manager, "_ensure", pause_return)
    task = asyncio.create_task(manager.ensure_async(hardware.model))
    closed = None
    try:
        await until(registered.is_set)
        assert manager._launches[hardware.model][0].pid == hardware.children[0].pid
        closed = asyncio.create_task(manager.aclose())
        await until(lambda: manager._active.cancelled.is_set())
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(closed, 2.5)
        assert hardware.children[0].poll() is None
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


@pytest.mark.asyncio
async def test_disabled_restore_does_not_checkout_full_pool_or_take_lifecycle_lock(device_home, monkeypatch):
    """Disabled hardware cannot enter the lifecycle worker behind a saturated pool."""
    from sqlalchemy import create_engine
    from storage.models import state_meta
    from storage import voice_hardware_setting as intent
    from core import device_listener
    from vibe.voicebox_settings import DEFAULT_MODEL, VoiceboxError

    engine = create_engine(f"sqlite:///{device_home / 'disabled.db'}", pool_size=1, max_overflow=0)
    state_meta.create(engine)
    with engine.begin() as conn:
        intent.set_enabled(conn, False)
    manager = device_listener.ManagedListeners(engine=engine, timeout=.1)
    entered = []
    original = device_listener.voicebox_change_lock

    @contextmanager
    def observe_lock(**kwargs):
        entered.append(True)
        with original(**kwargs):
            yield

    monkeypatch.setattr(device_listener, "voicebox_change_lock", observe_lock)
    task = None
    try:
        with engine.connect():
            task = asyncio.create_task(manager.ensure_async(DEFAULT_MODEL, startup=True))
            done, _ = await asyncio.wait({task}, timeout=.4)
            assert done, "voice-off restore waited for the shared pool"
            with pytest.raises(VoiceboxError, match="voice_hardware_off"):
                await task
            assert not entered
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await manager.aclose()
        engine.dispose()


def test_process_exits_with_permanently_stalled_optional_worker(device_home):
    """asyncio.run and interpreter shutdown must both finish with a stuck worker."""
    import textwrap

    code = textwrap.dedent('''
        import asyncio, threading, json
        import httpx
        from config.paths import get_state_dir, get_internal_server_status_path
        from core import internal_server
        from core.device_listener import ManagedListeners
        from storage import voice_hardware_setting as intent
        from storage.db import get_cached_sqlite_engine
        from tests.test_device_restore_lifecycle import controller_double
        from vibe.voicebox_settings import DEFAULT_MODEL
        entered = threading.Event()
        def stalled(*args, **kwargs):
            entered.set()
            threading.Event().wait()
        ManagedListeners._ensure = stalled
        with get_cached_sqlite_engine().begin() as conn:
            intent.set_enabled(conn, True)
            intent.set_desired_running(conn, DEFAULT_MODEL, True)
        async def main():
            controller = controller_double()
            path = get_state_dir() / "exit.sock"
            request = asyncio.create_task(internal_server.serve(controller, socket_path=path))
            while not entered.is_set():
                await asyncio.sleep(.005)
            async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(path)),
                                         base_url="http://localhost", timeout=1) as client:
                assert (await client.get("/internal/health")).status_code == 200
            request.cancel()
            print("stalled", flush=True)
            await asyncio.gather(request, return_exceptions=True)
            assert not path.exists()
            assert json.loads(get_internal_server_status_path().read_text())["state"] == "stopped"
            print("closed", flush=True)
        asyncio.run(main())
        print("exited", flush=True)
    ''')
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    try:
        try:
            output, errors = child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pytest.fail("optional worker blocked process exit (including default-executor shutdown)")
        assert child.returncode == 0, errors
        assert output.splitlines() == ["stalled", "closed", "exited"]
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=5)


@pytest.mark.asyncio
async def test_cancel_during_actual_popen_cannot_grant_late_child(hardware, monkeypatch):
    """Popen resumes after close; its inherited gate closes before any Codec/Store."""
    import threading
    from core.device_listener import ManagedListeners

    entered, release = threading.Event(), threading.Event()
    children = []
    original = subprocess.Popen
    marker = hardware.home / "codec-entered"
    delay_child_codec(marker)

    def delayed(args, *a, **kw):
        if "avibe_device.cli" not in args:
            return original(args, *a, **kw)
        entered.set()
        assert release.wait(5)
        child = original(args, *a, **kw)
        children.append(child)
        # Prove the child can end itself before the manager even gets its Popen.
        child.wait(timeout=3)
        return child

    monkeypatch.setattr(subprocess, "Popen", delayed)
    manager = hardware.manager
    request = asyncio.create_task(manager.ensure_async(hardware.model))
    try:
        await until(entered.is_set)
        await asyncio.wait_for(manager.aclose(), .8)
        assert manager._slot is not None  # A canceled caller has not released the worker.
        release.set()
        await until(lambda: manager._slot is None)
        with pytest.raises(asyncio.CancelledError):
            await request
        assert len(children) == 1 and children[0].returncode != 0
        assert not marker.exists()
        assert not manager._launches
        assert not any((hardware.root / name).exists() for name in
                       ("v2.json", "service-cert.pem", "serve.lock", "listener.json"))
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        for child in children:
            ManagedListeners._end_child(child)


@pytest.mark.asyncio
async def test_ready_child_rejects_requests_and_exits_on_precommit_cancel(hardware, monkeypatch):
    """Actual readiness is still provisional: no claim/WSS admission before commit."""
    import threading
    from avibe_device.v2_server import lease_held, verified_listener
    from tests.test_device_pairing_v2 import _pinned_context

    manager = hardware.manager
    entered, release = threading.Event(), threading.Event()
    original = manager._live

    def pause_ready(launch, child):
        live = original(launch, child)
        if live:
            entered.set()
            assert release.wait(5)
        return live

    monkeypatch.setattr(manager, "_live", pause_ready)
    request = asyncio.create_task(manager.ensure_async(hardware.model))
    try:
        await until(entered.is_set)
        child = hardware.children[0]
        assert verified_listener(hardware.root)["pid"] == child.pid
        snapshot = (hardware.root / "v2.json").read_bytes()
        async with httpx.AsyncClient(verify=_pinned_context(hardware.root), timeout=1) as client:
            url = f"https://127.0.0.1:{hardware.port}"
            assert (await client.post(url + "/device/v2/claim", json={})).status_code == 503
            assert (await client.get(url + "/device/v2/ws", headers={
                "Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            })).status_code == 503
        await asyncio.wait_for(manager.aclose(), .8)
        # The parent worker remains stuck at verified readiness. Only the child
        # monitor can terminate this precommit child and release its lease.
        await until(lambda: child.poll() is not None)
        assert manager._slot is not None and not lease_held(hardware.root)
        assert verified_listener(hardware.root) is None
        # An otherwise responsive child must unwind normally before the
        # startup monitor resorts to its bounded hard-exit fallback.
        assert not (hardware.root / "listener.json").exists()
        assert not (hardware.root / "control.sock").exists()
        release.set()
        await until(lambda: manager._slot is None)
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not manager._launches
        assert (hardware.root / "v2.json").read_bytes() == snapshot
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        await manager.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["eof", "deadline"])
async def test_startup_dependency_ends_actual_child_stuck_in_codec(hardware, end):
    """The child monitor, without a parent signal, ends blocked Codec startup."""
    import socket
    from avibe_device.v2_service import launch
    from core.device_listener import ManagedListeners

    marker = hardware.home / "codec-entered"
    delay_child_codec(marker)
    parent, inherited = socket.socketpair()
    child = None
    try:
        deadline = time.monotonic() + (4 if end == "eof" else 1)
        child = launch(hardware.root, bind="127.0.0.1", port=hardware.port,
                       startup_fd=inherited.fileno(), deadline=deadline)
        inherited.close()
        parent.sendall(b"S")
        await until(marker.exists)
        if end == "eof":
            parent.close()
        await until(lambda: child.poll() is not None)
        assert child.returncode != 0
        assert not (hardware.root / "serve.lock").exists()
        assert not (hardware.root / "v2.json").exists()
    finally:
        parent.close()
        inherited.close()
        if child is not None:
            ManagedListeners._end_child(child)


@pytest.mark.parametrize("expired", [False, True])
def test_gate_commit_then_eof_detaches_only_before_deadline(device_home, expired):
    """An ordered queued COMMIT wins over EOF only while its deadline is valid."""
    import socket
    import textwrap

    parent, inherited = socket.socketpair()
    deadline = time.monotonic() + (1 if expired else 3)
    code = textwrap.dedent('''
        import sys,time
        from avibe_device.v2_server import ManagedStartup
        gate = ManagedStartup(int(sys.argv[1]), float(sys.argv[2]))
        gate.wait_start()
        class SlowRead:
            # Pause after the monitor consumes C, before it publishes commit.
            # Main-thread check must not mistake the following EOF for cancel.
            def __getattr__(self, key):
                return getattr(original_socket, key)
            def recv(self, *args):
                data = original_socket.recv(*args)
                if data == b"C" and len(args) == 1:
                    time.sleep(.05)
                return data
        original_socket = gate.socket
        gate.socket = SlowRead()
        gate.prepared.set()
        print("prepared", flush=True)
        if sys.argv[3] == "True":
            # Suspend the entire process so C is queued before the monitor resumes
            # after expiry; no monkeypatch of the production clock or parser.
            import os,signal
            os.kill(os.getpid(), signal.SIGSTOP)
        while not gate.committed.wait(.001):
            gate.check()
        time.sleep(.1)
        gate.check()
        print("detached", flush=True)
    ''')
    child = subprocess.Popen([sys.executable, "-c", code, str(inherited.fileno()),
                              str(deadline), str(expired)], pass_fds=(inherited.fileno(),),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    inherited.close()
    try:
        parent.sendall(b"S")
        assert child.stdout.readline().strip() == "prepared"
        if expired:
            import signal
            # Wait for the actual stopped process before sending the grant.
            import psutil
            end = time.monotonic() + 1
            while psutil.Process(child.pid).status() != psutil.STATUS_STOPPED:
                assert time.monotonic() < end
                time.sleep(.005)
            parent.sendall(b"C")
            parent.close()
            time.sleep(max(0, deadline - time.monotonic()) + .05)
            child.send_signal(signal.SIGCONT)
        else:
            parent.sendall(b"C")
            parent.close()
        output, errors = child.communicate(timeout=3)
        if expired:
            assert child.returncode != 0 and "detached" not in output
        else:
            assert child.returncode == 0, errors
            assert output.strip() == "detached"
    finally:
        parent.close()
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=3)


def test_readonly_probe_requires_live_owned_wal_sidecars(device_home):
    """An uncheckpointed live WAL is current intent; absent sidecars stay absent."""
    import sqlite3
    from sqlalchemy import create_engine
    from core.device_listener import ManagedListeners, _Attempt
    from storage import voice_hardware_setting as intent
    from storage.models import state_meta
    from vibe.voicebox_settings import DEFAULT_MODEL, VoiceboxError

    path = device_home / "probe.db"
    engine = create_engine(f"sqlite:///{path}")
    state_meta.create(engine)
    manager = ManagedListeners(engine=engine)
    wal, shm = Path(str(path) + "-wal"), Path(str(path) + "-shm")

    def durable_snapshot():
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (path, wal) if p.exists()}

    try:
        with engine.connect() as keeper:
            keeper.exec_driver_sql("PRAGMA journal_mode=WAL")
            keeper.exec_driver_sql("PRAGMA wal_autocheckpoint=0")
            keeper.commit()
            for enabled in (True, False, True):
                with keeper.begin():
                    intent.set_enabled(keeper, enabled)
                    intent.set_desired_running(keeper, DEFAULT_MODEL, enabled)
                assert wal.stat().st_size > 0 and shm.stat().st_size > 0
                before = durable_snapshot()
                names = set(device_home.iterdir())
                assert manager._read_intent(DEFAULT_MODEL, _Attempt(time.monotonic() + 1)) == (enabled, enabled)
                assert durable_snapshot() == before
                assert set(device_home.iterdir()) == names
        engine.dispose()
        assert not wal.exists() and not shm.exists()
        before = durable_snapshot()
        names = set(device_home.iterdir())
        with pytest.raises(VoiceboxError, match="state_unavailable"):
            manager._read_intent(DEFAULT_MODEL, _Attempt(time.monotonic() + 1))
        assert durable_snapshot() == before
        assert set(device_home.iterdir()) == names
        # Opening a writer is exclusively test setup. Prove the DB was valid;
        # absence of a service-owned live WAL, rather than corruption, refused it.
        with sqlite3.connect(path) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        manager.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_repeated_cancel_cleans_real_ipc_before_stalled_worker_returns(device_home, monkeypatch):
    import json
    import threading
    from config.paths import get_internal_server_status_path
    from core import internal_server
    from core.device_listener import ManagedListeners
    from storage import voice_hardware_setting as intent
    from storage.db import get_cached_sqlite_engine
    from vibe.voicebox_settings import DEFAULT_MODEL, VoiceboxError, state_dir

    with get_cached_sqlite_engine().begin() as conn:
        intent.set_enabled(conn, True)
        intent.set_desired_running(conn, DEFAULT_MODEL, True)
    entered, release = threading.Event(), threading.Event()
    original = ManagedListeners._ensure

    def delayed(self, *args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ManagedListeners, "_ensure", delayed)
    controller = controller_double()
    path = device_home / "ipc.sock"
    task = asyncio.create_task(internal_server.serve(controller, socket_path=path))
    try:
        await until(entered.is_set)
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(path)),
                                    base_url="http://localhost", timeout=1) as client:
            assert (await client.get("/internal/health")).status_code == 200
        manager = controller.device_listeners
        task.cancel()
        for _ in range(20):
            if task.done():
                break
            await asyncio.sleep(.015)
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 1)
        assert not path.exists()
        assert json.loads(get_internal_server_status_path().read_text())["state"] == "stopped"
        assert manager._slot is not None
        with pytest.raises(VoiceboxError, match="listener_cancelled"):
            await manager.ensure_async(DEFAULT_MODEL)
        release.set()
        await until(lambda: manager._slot is None)
        assert not manager._launches
        assert not (state_dir() / "serve.lock").exists()
        assert not (state_dir() / "v2.json").exists()
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_canceled_legacy_preflight_cannot_later_migrate_intent(hardware, monkeypatch):
    """A confirmed Store read begun earlier gives no authority to a canceled write."""
    import threading
    from sqlalchemy import delete
    from avibe_device import v2_service
    from storage import voice_hardware_setting as intent
    from storage.models import state_meta
    from tests.test_device_listener import _intent, _pair

    _pair(hardware.root)
    with hardware.engine.begin() as conn:
        conn.execute(delete(state_meta))
        intent.set_enabled(conn, True)
    entered, release = threading.Event(), threading.Event()
    original = v2_service.status

    def delayed(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(v2_service, "status", delayed)
    before = (hardware.root / "v2.json").read_bytes()
    manager = hardware.manager
    request = asyncio.create_task(manager.ensure_async(hardware.model, startup=True))
    try:
        await until(entered.is_set)
        await asyncio.wait_for(manager.aclose(), .8)
        assert manager._slot is not None
        release.set()
        await until(lambda: manager._slot is None)
        with pytest.raises(asyncio.CancelledError):
            await request
        assert _intent(hardware) is None
        assert not hardware.children and not manager._launches
        assert (hardware.root / "v2.json").read_bytes() == before
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)


@pytest.mark.asyncio
async def test_timeout_retains_slot_until_actual_worker_exit(hardware, monkeypatch):
    import threading
    from vibe.voicebox_settings import VoiceboxError

    manager = hardware.manager
    manager.timeout = .1
    entered, release = threading.Event(), threading.Event()
    original = manager._read_intent
    submissions = []
    submit = manager._pool.submit

    def delayed(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)

    def counted(*args, **kwargs):
        submissions.append(True)
        return submit(*args, **kwargs)

    monkeypatch.setattr(manager, "_read_intent", delayed)
    monkeypatch.setattr(manager._pool, "submit", counted)
    request = asyncio.create_task(manager.ensure_async(hardware.model))
    try:
        await until(entered.is_set)
        with pytest.raises(VoiceboxError, match="listener_failed"):
            await asyncio.wait_for(request, .8)
        for _ in range(25):
            with pytest.raises(VoiceboxError, match="busy"):
                await manager.ensure_async(hardware.model)
        assert len(submissions) == 1 and manager._slot is not None
        release.set()
        await until(lambda: manager._slot is None)
        assert not hardware.children and not manager._launches
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        await manager.aclose()


@pytest.mark.asyncio
async def test_launch_rechecks_persisted_intent_after_plugin_preflight(hardware, monkeypatch):
    from avibe_device import v2_service
    from storage import voice_hardware_setting as intent
    from vibe.voicebox_settings import VoiceboxError

    original = v2_service.status

    def stop_after_read(*args, **kwargs):
        result = original(*args, **kwargs)
        # A released writer does not participate in the new instance lock.
        with hardware.engine.begin() as conn:
            intent.set_desired_running(conn, hardware.model, False)
        return result

    monkeypatch.setattr(v2_service, "status", stop_after_read)
    with pytest.raises(VoiceboxError, match="listener_not_desired"):
        await hardware.manager.ensure_async(hardware.model, startup=True)
    assert not hardware.children and not hardware.manager._launches
    await hardware.manager.aclose()


def test_probe_refuses_wal_owned_only_by_another_process(device_home):
    from sqlalchemy import create_engine
    from core.device_listener import ManagedListeners, _Attempt
    from vibe.voicebox_settings import DEFAULT_MODEL, VoiceboxError

    path = device_home / "foreign.db"
    child = subprocess.Popen(
        [sys.executable, "-c", "import sqlite3,sys\n"
         "db=sqlite3.connect(sys.argv[1])\n"
         "db.execute('PRAGMA journal_mode=WAL')\n"
         "db.execute('CREATE TABLE state_meta (key TEXT PRIMARY KEY,value TEXT)')\n"
         "db.commit()\nprint('ready',flush=True)\nsys.stdin.read()\n", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    engine = create_engine(f"sqlite:///{path}")
    manager = ManagedListeners(engine=engine)
    try:
        assert child.stdout.readline().strip() == "ready"
        files = [path, Path(str(path) + "-wal"), Path(str(path) + "-shm")]
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
        with pytest.raises(VoiceboxError, match="state_unavailable"):
            manager._read_intent(DEFAULT_MODEL, _Attempt(time.monotonic() + 1))
        assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files} == before
    finally:
        child.communicate(timeout=3)
        manager.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_codec_nested_process_is_outside_listener_exit_guarantee(hardware):
    """The listener exits promptly; an already spawned verifier is not subtree-joined."""
    import socket
    from avibe_device.v2_service import launch
    from core.device_listener import ManagedListeners

    entered = hardware.home / "nested-entered"
    finished = hardware.home / "nested-finished"
    nested = (
        "import os,pathlib,time,sys\n"
        "try:\n os.fstat(int(sys.argv[1]))\n"
        "except OSError:\n pass\n"
        "else:\n raise RuntimeError('startup descriptor leaked')\n"
        f"pathlib.Path({str(entered)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(1.2)\n"
        f"pathlib.Path({str(finished)!r}).touch()\n"
    )
    startup = next(Path(path) / "sitecustomize.py" for path in os.environ["PYTHONPATH"].split(os.pathsep)
                   if (Path(path) / "voice-codec-test.json").is_file())
    with startup.open("a") as stream:
        stream.write(
            "\nfrom core import voice_codec_runtime as _codec\n"
            "import subprocess as _subprocess, sys as _sys\n"
            "_verified = _codec.verified_library\n"
            "def _nested_verified():\n"
            " fd = _sys.argv[_sys.argv.index('--startup-fd') + 1]\n"
            f" _subprocess.run([_sys.executable, '-S', '-c', {nested!r}, fd], timeout=5, start_new_session=True)\n"
            " return _verified()\n"
            "_codec.verified_library = _nested_verified\n"
        )
    parent, inherited = socket.socketpair()
    child = None
    try:
        child = launch(hardware.root, bind="127.0.0.1", port=hardware.port,
                       startup_fd=inherited.fileno(), deadline=time.monotonic() + 4)
        inherited.close()
        parent.sendall(b"S")
        await until(entered.exists)
        parent.close()
        await until(lambda: child.poll() is not None)
        assert child.returncode != 0 and not finished.exists()
        # The benign verifier ends on its own; no PID or process-group signals.
        await until(finished.exists)
        assert not (hardware.root / "v2.json").exists()
        assert not (hardware.root / "serve.lock").exists()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", hardware.port))
    finally:
        parent.close()
        inherited.close()
        if child is not None:
            ManagedListeners._end_child(child)
        if entered.exists():
            await until(finished.exists)
