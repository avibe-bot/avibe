"""Managed launches preserve durable intent and prove authority with real children.

Existing pairing tests cover detached plugin start, not Controller ownership or
startup-only migration. These tests exercise that boundary with real isolated
leases, sockets and subprocesses. Full hardware-to-Session delivery lives in the
Session scenario suite.
"""
from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from tests.fixtures.voice_codec import voice_codec  # noqa: F401

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Managed listeners require Unix peer identity")


@pytest.fixture
def listener_home(monkeypatch):
    # Both plugin control and test UDS paths must fit macOS's 104-byte limit.
    with tempfile.TemporaryDirectory(prefix="avml-", dir="/tmp") as directory:
        monkeypatch.setenv("AVIBE_HOME", directory)
        package = Path(__file__).resolve().parents[1] / "packaging" / "avibe-device"
        monkeypatch.syspath_prepend(str(package))
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(package), os.environ.get("PYTHONPATH", "")]))
        yield Path(directory).resolve()


@pytest.fixture
def hardware(listener_home, voice_codec, monkeypatch):
    from avibe_device import v2_service
    from config import paths
    from core.device_listener import ManagedListeners
    from storage import voice_hardware_setting as intent
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from vibe import voicebox_settings as settings

    # Prove the production path resolver and database live in this test before
    # the first representative intent write or child launch.
    assert paths.get_state_dir().is_relative_to(listener_home)
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        intent.set_enabled(conn, True)
        intent.set_desired_running(conn, settings.DEFAULT_MODEL, True)
    monkeypatch.setattr(settings, "lan_address", lambda: "127.0.0.1")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(settings, "LISTENER_PORT", port)
    children = []
    original = v2_service.launch

    def record_launch(*args, **kwargs):
        child = original(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(v2_service, "launch", record_launch)
    context = SimpleNamespace(
        manager=ManagedListeners(engine=engine, timeout=5), engine=engine,
        model=settings.DEFAULT_MODEL, root=settings.state_dir(), children=children,
        port=port, home=listener_home,
    )
    try:
        yield context
    finally:
        # Only the Popen handles this fixture actually created are signalled.
        for child in children:
            ManagedListeners._end_child(child)
            child.wait(timeout=5)
        engine.dispose()


def _intent(hardware):
    from storage import voice_hardware_setting

    with hardware.engine.connect() as conn:
        return voice_hardware_setting.desired_running(conn, hardware.model)


def _pair(root, *, confirmed=True):
    from avibe_device.v2 import Store
    from tests.test_device_pairing_v2 import Device, fingerprint_of

    store = Store(root)
    device = Device(fingerprint_of(root))
    code = device.claim(store, {})["code"]
    store.redeem(code, "main")
    assert device.claim(store, {}) == {"state": "bound"}
    if confirmed:
        headers = device.ws_headers()
        store.admit(fingerprint=device.fingerprint, public_key=headers["Device-Key"],
                    counter=headers["Device-Counter"], signature=headers["Device-Signature"])
    return store.status()["binding"]


@pytest.mark.asyncio
async def test_ensure_owns_its_actual_child_and_verifies_kernel_peer(hardware):
    """A ready lease alone never grants a different Controller launch authority."""
    from avibe_device.v2_server import cooperative_stop_v2
    from core.control_ipc import unix_peer_identity
    from core.device_listener import ManagedListeners
    from vibe.voicebox_settings import VoiceboxError

    manager, model = hardware.manager, hardware.model
    launch = await manager.ensure_async(model)
    assert launch.pid == hardware.children[0].pid
    assert await manager.ensure_async(model) is launch
    assert await manager.ensure_async(model, startup=True) is launch
    assert len(hardware.children) == 1
    with pytest.raises(FrozenInstanceError):
        launch.pid = os.getpid()
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(str(hardware.root / "control.sock"))
        peer = unix_peer_identity(client)
        assert manager.verify_peer(peer) == launch
        with pytest.raises(VoiceboxError, match="listener_unverified"):
            ManagedListeners(engine=hardware.engine).verify_peer(peer)
    with pytest.raises(VoiceboxError, match="listener_unverified"):
        manager.verify_peer(None)
    cooperative_stop_v2(hardware.root)
    hardware.children[0].wait(timeout=5)
    with pytest.raises(VoiceboxError, match="listener_unverified"):
        manager.verify_peer(peer)
    assert _intent(hardware) is True
    restarted = await manager.ensure_async(model)
    assert restarted.launch_id != launch.launch_id
    assert restarted.pid == hardware.children[1].pid


@pytest.mark.parametrize("enabled,desired,paired,startup,starts", [
    (True, None, True, False, False),
    (True, None, True, True, True),
    (True, None, False, True, False),
    (True, None, "unconfirmed", True, False),
    (True, False, True, True, False),
    (False, None, True, True, False),
    (True, True, False, False, True),
])
@pytest.mark.asyncio
async def test_only_enabled_confirmed_legacy_startup_migrates_absent_intent(
    hardware, enabled, desired, paired, startup, starts,
):
    """General ensure cannot create intent; explicit off survives startup."""
    from sqlalchemy import delete
    from storage import voice_hardware_setting as intent
    from storage.models import state_meta
    from vibe.voicebox_settings import VoiceboxError

    if paired:
        _pair(hardware.root, confirmed=paired != "unconfirmed")
    with hardware.engine.begin() as conn:
        conn.execute(delete(state_meta))
        intent.set_enabled(conn, enabled)
        if desired is not None:
            intent.set_desired_running(conn, hardware.model, desired)
    if starts:
        await hardware.manager.ensure_async(hardware.model, startup=startup)
    else:
        with pytest.raises(VoiceboxError, match="voice_hardware_off|listener_not_desired"):
            await hardware.manager.ensure_async(hardware.model, startup=startup)
    assert bool(hardware.children) is starts
    assert _intent(hardware) is (True if starts else desired)


@pytest.mark.asyncio
async def test_startup_cooperatively_replaces_old_detached_listener_preserving_binding(hardware):
    """Old-host/new-plugin start remains detached; only startup can take it over."""
    from avibe_device import v2_service
    from vibe.voicebox_settings import VoiceboxError

    binding = _pair(hardware.root)
    legacy = v2_service.start(hardware.root, bind="127.0.0.1", port=hardware.port)
    old = hardware.children[0]
    assert legacy["listener"] and old.poll() is None
    # Released start keeps its existing idempotent contract.
    assert v2_service.start(hardware.root, bind="127.0.0.1", port=hardware.port)["listener"]
    assert len(hardware.children) == 1
    competing = v2_service.launch(hardware.root, bind="127.0.0.1", port=hardware.port)
    assert competing.pid != old.pid
    assert competing.wait(timeout=5) != 0
    assert old.poll() is None
    with pytest.raises(VoiceboxError, match="listener_already_running"):
        await hardware.manager.ensure_async(hardware.model)
    assert old.poll() is None
    launch = await hardware.manager.ensure_async(hardware.model, startup=True)
    old.wait(timeout=5)
    assert launch.pid == hardware.children[2].pid != old.pid
    assert v2_service.status(hardware.root)["binding"] == binding
    assert _intent(hardware) is True


@pytest.mark.asyncio
async def test_unknown_or_unreleased_lease_never_gets_replaced(hardware):
    """A held lease with no verified identity cannot trigger launch or a signal."""
    from avibe_device import lifecycle
    from vibe.voicebox_settings import VoiceboxError

    lease = SimpleNamespace(root=hardware.root)
    with lifecycle.locked(lease):
        fd = lifecycle.claim(lease)
    try:
        with pytest.raises(VoiceboxError, match="listener_unverified"):
            await hardware.manager.ensure_async(hardware.model, startup=True)
        assert not hardware.children
        assert _intent(hardware) is True
    finally:
        os.close(fd)


@pytest.mark.asyncio
async def test_failed_cooperative_stop_keeps_holder_and_intent(hardware):
    """Loss of the identified holder's control endpoint fails closed."""
    from avibe_device import v2_service
    from vibe.voicebox_settings import VoiceboxError

    v2_service.start(hardware.root, bind="127.0.0.1", port=hardware.port)
    child = hardware.children[0]
    (hardware.root / "control.sock").unlink()
    with pytest.raises(VoiceboxError, match="listener_still_running"):
        await hardware.manager.ensure_async(hardware.model, startup=True)
    assert child.poll() is None and len(hardware.children) == 1
    assert _intent(hardware) is True


@pytest.mark.asyncio
async def test_old_plugin_management_survives_but_managed_start_refuses(hardware, monkeypatch):
    from avibe_device import v2_service
    from vibe import voicebox_settings as settings

    monkeypatch.delattr(v2_service, "SESSION_BINDING_VERSION")
    assert settings.load_plugin() == (v2_service, None)
    assert v2_service.status(hardware.root)["version"] == 2
    with pytest.raises(settings.VoiceboxError, match="plugin_unsupported"):
        await hardware.manager.ensure_async(hardware.model)
    assert _intent(hardware) is True and not hardware.children


@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.asyncio
async def test_failed_start_is_not_running_and_preserves_intent(hardware, startup):
    """A real child failing to bind cannot leave late readiness or clear intent."""
    from avibe_device.v2_server import listener
    from vibe.voicebox_settings import VoiceboxError

    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", hardware.port))
        occupied.listen()
        with pytest.raises(VoiceboxError, match="listener_failed"):
            await hardware.manager.ensure_async(hardware.model, startup=startup)
    assert hardware.children and hardware.children[0].poll() is not None
    assert listener(hardware.root) is None
    assert _intent(hardware) is True


@pytest.mark.asyncio
async def test_wrapper_process_cannot_borrow_the_ready_listeners_identity(hardware, monkeypatch):
    """A launcher shim returning a different child cannot establish authority."""
    import asyncio
    import subprocess
    import sys
    import time
    from avibe_device import v2_service
    from avibe_device.v2_server import verified_listener
    from core.control_ipc import unix_peer_identity
    from vibe.voicebox_settings import VoiceboxError

    actual_launch = v2_service.launch

    def wrapped_launch(*args, **kwargs):
        # A shim which starts an independent detached child cannot return a
        # different Popen as authority, even if that detached child is ready.
        detached = {key: value for key, value in kwargs.items() if key != "startup_fd"}
        actual = actual_launch(*args, **detached)
        deadline = time.monotonic() + 5
        while verified_listener(hardware.root) is None:
            assert actual.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        # Both are real children recorded for cleanup; no PID/lease is provided
        # to the manager. The wrapper handle is intentionally not the server.
        wrapper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        hardware.children.append(wrapper)
        return wrapper

    monkeypatch.setattr(v2_service, "launch", wrapped_launch)
    hardware.manager.timeout = 0.1
    with pytest.raises(VoiceboxError, match="listener_failed"):
        await hardware.manager.ensure_async(hardware.model)
    # A bounded caller can return while a shim is still inside Popen/readiness.
    # Its slot remains reserved until that actual worker finishes own cleanup.
    async with asyncio.timeout(5):
        while hardware.manager._slot is not None:
            await asyncio.sleep(.01)
    actual, wrapper = hardware.children
    assert actual.poll() is None and wrapper.poll() is not None
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(str(hardware.root / "control.sock"))
        peer = unix_peer_identity(client)
    assert peer.pid == actual.pid
    with pytest.raises(VoiceboxError, match="listener_unverified"):
        hardware.manager.verify_peer(peer)
    assert _intent(hardware) is True


@pytest.mark.asyncio
async def test_active_lease_identity_is_rechecked_on_each_peer_validation(hardware):
    """A stale registration never survives withdrawal of its readiness."""
    from core.control_ipc import unix_peer_identity
    from vibe.voicebox_settings import VoiceboxError

    launch = await hardware.manager.ensure_async(hardware.model)
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(str(hardware.root / "control.sock"))
        peer = unix_peer_identity(client)
    assert hardware.manager.verify_peer(peer) == launch
    record = json.loads((hardware.root / "listener.json").read_text())
    assert record["start_token"] == launch.start_token and record["nonce"] == launch.lease_nonce
    (hardware.root / "listener.json").unlink()
    with pytest.raises(VoiceboxError, match="listener_unverified"):
        hardware.manager.verify_peer(peer)
    with pytest.raises(VoiceboxError, match="listener_already_running"):
        await hardware.manager.ensure_async(hardware.model)
    assert len(hardware.children) == 1


def test_change_lock_serializes_other_processes(listener_home):
    """UI and Controller using separate processes share one instance lock."""
    import subprocess
    import sys
    from core.device_listener import voicebox_change_lock

    with voicebox_change_lock():
        child = subprocess.Popen(
            [sys.executable, "-c",
             "from core.device_listener import voicebox_change_lock\n"
             "print('waiting', flush=True)\n"
             "with voicebox_change_lock(): print('acquired', flush=True)\n"],
            stdout=subprocess.PIPE, text=True,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        )
        try:
            assert child.stdout.readline().strip() == "waiting"
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=0.1)
        except BaseException:
            child.terminate()
            child.wait(timeout=5)
            raise
    try:
        output, _ = child.communicate(timeout=5)
        assert child.returncode == 0 and output.strip() == "acquired"
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)


@pytest.mark.asyncio
async def test_unsupported_platform_has_a_typed_boundary_before_posix_calls(monkeypatch):
    """Simulate platform refusal only; this is not native Windows validation."""
    from core import device_listener
    from core.device_listener import ManagedListeners, voicebox_change_lock
    from vibe.voicebox_settings import VoiceboxError

    import threading

    manager = ManagedListeners()
    acquired = threading.Event()

    def cleanup_mutation():
        with voicebox_change_lock():
            acquired.set()

    with monkeypatch.context() as patch:
        # Only this boundary sees Windows. Changing process-wide os.name also
        # makes unrelated cold imports choose WindowsPath on the POSIX runner.
        patch.setattr(device_listener, "os", SimpleNamespace(name="nt"))
        # Cleanup remains usable on Windows; management and peer authority do not.
        with voicebox_change_lock():
            other = threading.Thread(target=cleanup_mutation)
            other.start()
            assert not acquired.wait(.05)
        other.join(timeout=1)
        assert acquired.is_set() and not other.is_alive()
        with pytest.raises(VoiceboxError, match="unsupported_platform"):
            await manager.ensure_async("cores3")
        with pytest.raises(VoiceboxError, match="unsupported_platform"):
            manager.verify_peer(None)
    manager.close()
