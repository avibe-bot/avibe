"""Native UI listener contract; no Avibe process or external connection."""

import asyncio
import socket
import sys
import time
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from vibe.ui_network_access import active_listeners, loopback_target


def test_native_loopback_listener_lifecycle():
    async def exercise():
        loop = asyncio.get_running_loop()
        accepted = loop.create_future()

        def connected(reader, writer):
            accepted.set_result((reader, writer))

        server = await asyncio.start_server(connected, '127.0.0.1', 0, start_serving=False)
        ui = SimpleNamespace(started=True, servers=[server])
        try:
            assert not active_listeners(ui)
            await server.start_serving()
            port = server.sockets[0].getsockname()[1]
            assert port > 0
            listeners = active_listeners(ui)
            assert [(str(item.address), item.port) for item in listeners] == [('127.0.0.1', port)]
            assert loopback_target(listeners, port) == '127.0.0.1'
            with ExitStack() as clients:
                reader, writer = await asyncio.open_connection('127.0.0.1', port)
                clients.callback(writer.close)
                _, peer = await accepted
                clients.callback(peer.close)
                server.close()
                assert not active_listeners(ui)
                # Stop accepting without losing a reply on an accepted connection.
                peer.write(b'done')
                await peer.drain()
                assert await reader.readexactly(4) == b'done'
            await asyncio.gather(writer.wait_closed(), peer.wait_closed())
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(asyncio.wait_for(exercise(), timeout=10))


@pytest.mark.skipif(sys.platform != "win32", reason="Winsock exclusive-bind error")
def test_windows_exclusive_wildcard_reports_occupied_loopback_port(monkeypatch, tmp_path):
    from core.services import settings
    from vibe import runtime, ui_server

    result = tmp_path / "bind-result"
    monkeypatch.setenv(runtime._UI_BIND_RESULT_ENV, str(result))
    monkeypatch.setattr(runtime, "register_ui_start", lambda: None)
    monkeypatch.setattr(settings, "load_config", lambda: SimpleNamespace())
    monkeypatch.setattr(ui_server, "_configure_ui_logging", lambda _: None)
    monkeypatch.setattr(ui_server, "shutdown_service_logging", lambda: None)
    monkeypatch.setattr(ui_server, "_start_remote_monitors", lambda *args, **kwargs: None)
    monkeypatch.setattr(ui_server, "_start_instance_address", lambda: None)
    monkeypatch.setattr(ui_server, "_create_ui_server", lambda _: pytest.fail("unexpected listener"))
    monkeypatch.setattr(time, "sleep", lambda _: None)

    with socket.socket() as holder:
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # A bound wildcard socket is enough; do not accept traffic on it.
        holder.bind(("0.0.0.0", 0))
        with pytest.raises(OSError) as failure:
            ui_server.run_ui_server("127.0.0.1", holder.getsockname()[1])

    assert (getattr(failure.value, "winerror", None) or failure.value.errno) == 10013
    assert result.read_text(encoding="ascii") == "in_use"
