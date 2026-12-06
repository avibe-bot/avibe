"""Managed window evidence is independent of bootstrap and of CLI pairing."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from tests.fixtures.device_test_helpers import ASYNC_WAIT_TIMEOUT_SECONDS, CHILD_READY_TIMEOUT_SECONDS

pytestmark = pytest.mark.skipif(os.name == "nt", reason="The plugin uses owner-private POSIX state")
MAC = "02:00:00:00:00:01"
HOST = "127.0.0.1"
PORT = 19765


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "packaging" / "avibe-device"))
    from avibe_device.pairing import Pairing

    return Pairing(tmp_path / "state")


def start(store, port=PORT):
    from avibe_device.attempt import ManagedWindow

    return ManagedWindow(store, device_id=MAC, bot="main", bind=HOST, port=port)


@pytest.mark.parametrize("offered", [True, False])
@pytest.mark.parametrize("end", ["cancel", "expire", "process_loss"])
def test_window_closure_preserves_every_possible_recipient(store, monkeypatch, offered, end):
    from avibe_device import attempt

    now = 50
    monkeypatch.setattr(attempt, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: 12345))
    window = start(store)
    try:
        assert not attempt.attempt_status(store)["open"]
        assert window.response(MAC) is None
        window.ready()
        observed = attempt.attempt_status(store)
        assert observed == {"attempt_id": window.id, "expires_at": 12465, "open": True, "confirmed_at": None,
                            "host": HOST, "port": PORT}
        assert window.response("not-the-selected-board") is None
        if offered:
            simulated = window.response(MAC)["websocket"]
            assert attempt.attempt_status(store) == observed
        if end == "cancel":
            attempt.close_attempt(store, observed["attempt_id"])
            assert window.response(MAC) is None
        elif end == "expire":
            now += 120
            assert window.response(MAC) is None  # hard deadline even before maintenance tick
            window.tick()
        else:
            # Kernel releases the lease without the worker running its finally block.
            os.close(window.fd)
            window.fd = None
            assert not attempt.attempt_status(store)["open"]
            attempt.close_attempt(store, observed["attempt_id"])
        assert store.status()["paired"] is offered
        if offered:
            assert not attempt.attempt_status(store)["open"]
            assert attempt.attempt_status(store)["confirmed_at"] is None
            assert store.accepts(MAC, "Bearer " + simulated["token"])
            with pytest.raises(ValueError, match="revoke_existing_device_first"):
                start(store)
        else:
            assert attempt.attempt_status(store) is None
    finally:
        window.close()


def test_cancel_and_publish_have_one_serial_outcome(store):
    from avibe_device import attempt

    for _ in range(10):
        window = start(store)
        window.ready()
        barrier = threading.Barrier(2)

        def cancel():
            barrier.wait(timeout=3)
            attempt.close_attempt(store, window.id)

        try:
            with ThreadPoolExecutor() as pool:
                pending = pool.submit(cancel)
                barrier.wait(timeout=3)
                document = window.response(MAC)
                pending.result(timeout=3)
            assert store.status()["paired"] == bool(document)
            assert not window.response(MAC)
        finally:
            window.close()
            store.revoke()
        successor = start(store)
        try:
            successor.ready()
            with pytest.raises(ValueError, match="attempt_changed"):
                attempt.close_attempt(store, window.id)
            assert attempt.attempt_status(store)["open"]
        finally:
            successor.close()


def test_legacy_pair_has_no_inferred_attempt_or_automatic_removal(store):
    from avibe_device import attempt

    credential = store.pair("legacy")
    store.enable(True)
    before = store.read()
    assert attempt.attempt_status(store) is None
    with pytest.raises(ValueError, match="revoke_existing_device_first"):
        start(store)
    with pytest.raises(ValueError, match="attempt_changed"):
        attempt.close_attempt(store, "not-an-attempt")
    attempt.confirm(store, "legacy", "Bearer " + credential, before["generation"])
    assert store.read() == before


@pytest.mark.asyncio
async def test_managed_serve_owns_endpoint_and_exits_on_unused_cancellation(store, monkeypatch):
    import asyncio
    from tempfile import TemporaryDirectory
    import socket
    import aiohttp
    pytest.importorskip("audioop")
    from avibe_device import attempt, cli
    from avibe_device.host import Host
    from avibe_device.pairing import Pairing

    async def fake_call(self, action, **_):
        assert action == "close_device"
        return {}

    monkeypatch.setattr(Host, "call", fake_call)
    # macOS limits Unix control socket paths to 104 bytes.
    with TemporaryDirectory(dir="/tmp", prefix="avmw-") as short:
        pairing = Pairing(Path(short))
        with socket.socket() as reserve:
            reserve.bind((HOST, 0))
            port = reserve.getsockname()[1]
        stopped = asyncio.Event()
        worker = asyncio.create_task(cli.serve(pairing, bind=HOST, port=port, inactivity=20, threshold=600,
                                               stopped=stopped, managed_pair=(MAC, "main")))
        try:
            async def wait_ready():
                while not (status := attempt.attempt_status(pairing) or {}).get("open"):
                    if worker.done():
                        await worker
                        pytest.fail("listener exited before readiness")
                    await asyncio.sleep(0.01)
                return status

            status = await asyncio.wait_for(wait_ready(), CHILD_READY_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession() as client:
                async with client.post(f"http://{status['host']}:{status['port']}/device/ota") as reply:
                    assert reply.status == 403
            attempt.close_attempt(pairing, status["attempt_id"])
            await asyncio.wait_for(asyncio.shield(worker), ASYNC_WAIT_TIMEOUT_SECONDS)
            assert not pairing.status()["running"] and not pairing.status()["paired"]
        finally:
            stopped.set()
            await worker


@pytest.mark.asyncio
@pytest.mark.parametrize("proof", ["ws", "recheck"])
async def test_real_board_routes_separate_emission_close_and_late_confirmation(store, proof, caplog, capsys):
    from aiohttp.test_utils import TestClient, TestServer
    pytest.importorskip("audioop")
    from avibe_device import attempt
    from avibe_device.cli import main
    from avibe_device.server import create_app

    window = start(store)
    window.ready()
    # Use one real loopback-only socket, closed before this case returns.
    app = create_app(store, object(), provision=window)
    async with TestClient(TestServer(app, host=HOST)) as client:
        device = {"Device-Id": MAC}
        path = "/device/ota"
        try:
            reply = await client.post(path, headers=device)
            assert reply.status == 200
            secret = (await reply.json())["websocket"]["token"]
            assert attempt.attempt_status(store)["confirmed_at"] is None
            attempt.close_attempt(store, window.id)
            reply = await client.post(path, headers=device)
            assert reply.status == 403
            reply = await client.post(path, headers={**device, "Authorization": "Bearer fixture-wrong"})
            assert reply.status == 403
            assert attempt.attempt_status(store)["confirmed_at"] is None
            auth = {**device, "Authorization": "Bearer " + secret}
            if proof == "ws":
                ws = await client.ws_connect("/device/ws", headers=auth)
                await ws.close()
            else:
                reply = await client.post(path, headers=auth)
                assert reply.status == 200
                assert set((await reply.json())["websocket"]) == {"version", "url"}
            assert attempt.attempt_status(store)["confirmed_at"] is not None
            attempt.close_attempt(store, window.id)
            assert store.accepts(MAC, auth["Authorization"])
            assert main(["--state-dir", str(store.root), "window-status"]) == 0
            output = capsys.readouterr()
            assert set(json.loads(output.out)) == {"version", "attempt"}
            for value in (secret, hashlib.sha256(secret.encode()).hexdigest(), "Bearer "):
                assert value not in output.out + output.err + caplog.text
        finally:
            window.close()
