"""Contracts at the Workbench live-read boundaries (no external services)."""

import pytest

from vibe import ui_server
from vibe.authorization import instance_owner_context
from vibe.ui_compat import g


@pytest.mark.parametrize(("method", "path", "peer", "host", "headers", "direct", "docker", "fast", "allow"), [
    ("GET", "/health", "127.0.0.1", "localhost", {}, False, False, True, True),
    ("GET", "/health", "::1", "[::1]", {}, False, False, True, True),
    *[(method, path, "127.0.0.1", "localhost", {}, False, False, False, True)
      for method, path in (("HEAD", "/health"), ("POST", "/health"), ("GET", "/health/"))],
    *[("GET", "/health", "127.0.0.1", "localhost", {header: value}, False, False, False, False)
      for header, value in (("Forwarded", "proto=https"), ("X-Forwarded-For", "192.0.2.7"),
                            ("X-Forwarded-Host", "proxy.invalid"), ("X-Forwarded-Proto", "https"),
                            ("CF-Connecting-IP", "192.0.2.7"))],
    ("GET", "/health", "127.0.0.1", "localhost", {}, True, False, False, False),
    ("GET", "/health", "127.0.0.1", "public.invalid", {}, False, False, False, False),
    ("GET", "/health", "192.0.2.7", "localhost", {}, False, False, False, False),
    ("GET", "/health", "172.17.0.1", "localhost", {}, False, True, False, True),
])
def test_only_strict_loopback_health_skips_cookie_config(monkeypatch, method, path, peer, host, headers,
                                                         direct, docker, fast, allow):
    # Observe the owning hook: a route-only status test cannot distinguish the
    # costly original read, and outer Host fences can mask a broader exemption.
    reads = []
    monkeypatch.setattr(ui_server, "_load_remote_access_config", lambda **_: reads.append(1))
    monkeypatch.setattr(ui_server, "_is_trusted_docker_peer", lambda: docker)
    with ui_server.app.test_request_context(path, method=method, base_url=f"http://{host}", headers=headers) as req:
        req._request.scope["client"] = (peer, 5123)
        if direct:
            req._request.scope[ui_server.DIRECT_INGRESS_SCOPE_KEY] = {"listener": "direct"}
        result = ui_server.enforce_remote_access_cookie()
        if allow:
            assert result is None
            assert g.authorization_context == instance_owner_context()
        else:
            response, status = result
            assert status == 503
            assert b"remote_access_config_unavailable" in response.body
        assert len(reads) == (0 if fast else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["input", "resize", "output", "exit"])
async def test_terminal_checks_the_selected_handoff_after_revocation(monkeypatch, tmp_path, direction):
    """An idle monitor cannot cancel an already queued item in time. No shell is started."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from core import terminal_service
    from tests.test_remote_authorization_revision import _organization_claims, _paired_config
    from vibe import remote_access
    from vibe.show_live_authority import InstanceStreamFence, ShowAccessEnded

    config = _paired_config(tmp_path)
    cookie = remote_access.make_session_cookie(config, "owner@example.com", "terminal-owner",
                                               session_claims=_organization_claims(config, role="owner"))
    fence = InstanceStreamFence.admit(cookie, "alex.avibe.bot")
    service = terminal_service.TerminalService()
    conn = SimpleNamespace(master_fd=42, touch=lambda: None)
    sink = AsyncMock()
    monkeypatch.setattr(service, "_write_all", sink)
    monkeypatch.setattr(service, "resize", sink)
    if direction != "input":
        assert remote_access.revoke_browser_session(fence.identity)
    websocket = SimpleNamespace(send_text=sink, send_bytes=sink, receive=AsyncMock(return_value={
        "type": "websocket.receive", **({"bytes": b"x"} if direction == "input" else {"text": '{"type":"resize","cols":80,"rows":25}'}),
    }))
    with pytest.raises(ShowAccessEnded) as denied:
        if direction == "exit":
            await terminal_service._send_exit_status(websocket, 0, fence.check)
        elif direction == "output":
            # A ready PTY buffer is not a grant; use a test-owned pipe rather than a process.
            import os
            read_fd, write_fd = os.pipe()
            try:
                os.write(write_fd, b"output")
                conn.master_fd = read_fd
                os.set_blocking(read_fd, False)
                await service._pump_output(websocket, conn, fence.check)
            finally:
                os.close(read_fd)
                os.close(write_fd)
        elif direction == "input":
            # The signed-in owner sends a key before tmux has painted. Sign out
            # after receive but before opening the first-paint input barrier.
            state = terminal_service._TerminalInput(connection=conn)
            pump = asyncio.create_task(service._pump_input(websocket, state, fence.check))
            try:
                await asyncio.sleep(0)
                websocket.receive.assert_awaited_once()
                sink.assert_not_awaited()
                assert not pump.done() and not state.ready.is_set()
                assert remote_access.revoke_browser_session(fence.identity)
                state.ready.set()
                await asyncio.wait_for(pump, 2)
            finally:
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
        else:
            await service._pump_input(websocket, terminal_service._TerminalInput(connection=conn), fence.check)
    assert denied.value.state == "invalid_identity"
    sink.assert_not_awaited()


@pytest.mark.parametrize("wake", ["unread", "ping"])
def test_owner_revoked_during_workbench_projection_cannot_receive_the_selected_frame(tmp_path, monkeypatch, wake):
    """A check before projection is too early, even when the event was queued while signed in."""
    from unittest.mock import Mock
    from starlette.websockets import WebSocketDisconnect
    from tests.test_remote_authorization_revision import _organization_claims, _paired_config
    from vibe import remote_access
    from vibe.sse_broker import broker
    from vibe.ui_compat import TEST_REMOTE_ADDR_HEADER

    config = _paired_config(tmp_path)
    assert remote_access.binding_is_ready(config)
    cookie = remote_access.make_session_cookie(config, "owner@example.com", "owner-1",
                                               session_claims=_organization_claims(config, role="owner"))
    identity = remote_access.parse_session_identity(config, cookie)
    headers = {"Origin": "https://alex.avibe.bot", TEST_REMOTE_ADDR_HEADER: "203.0.113.10",
               "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={cookie}"}
    resolves = Mock(wraps=remote_access.resolve_current_authorization)
    monkeypatch.setattr(remote_access, "resolve_current_authorization", resolves)
    project = ui_server._workbench_event_payload_for_context

    def project_then_revoke(context, kind, event):
        result = project(context, kind, event)
        if kind == "inbox.unread.changed":
            assert remote_access.revoke_browser_session(identity)
        return result

    monkeypatch.setattr(ui_server, "_workbench_event_payload_for_context", project_then_revoke)
    with ui_server.app.test_client().websocket_connect("wss://alex.avibe.bot/api/events", headers=headers) as socket:
        for _ in range(3):
            socket.receive_text()
        for n in range(2):
            broker.publish("message.new", {"text": f"allowed-{n}"})
            assert f"allowed-{n}" in socket.receive_text()
        assert resolves.call_count == 1
        if wake == "unread":
            broker.publish("inbox.unread.changed", {"unread_by_session": {"private": 9}})
        else:
            # There is no broker wakeup. A client ping must go to the same
            # fenced writer, not send an unauthenticated heartbeat directly.
            assert remote_access.revoke_browser_session(identity)
            socket.send_text("ping")
        assert socket.receive_text().startswith("event: remote.authorization\n")
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()
        assert closed.value.code == 4401


def test_a_live_proof_does_not_end_the_accounts_event_streams(monkeypatch):
    """A request that proves access live (the Health clear) re-stamps the account's shared claims row.

    A new ``claims_issued_at`` is not a new authority: every stream of that account, on whatever
    page, must stay open. In 3.2.10 the device list made that proof on every read and each stream
    ended; the pages re-validated, the Devices page read again, and the account's clients remounted
    together without end. The list no longer proves (``test_device_health_clear``); what still does
    must not end streams either.
    """
    from sqlalchemy import text
    from storage.db import get_cached_sqlite_engine
    from tests.test_device_health_cleanup import pair_health_install
    from tests.test_instance_device_registry import ORIGIN, _config, client, listing, login
    from vibe import remote_access
    from vibe.sse_broker import broker
    from vibe.ui_compat import TEST_REMOTE_ADDR_HEADER

    config = _config()
    config.save()
    pair_health_install(config, monkeypatch)
    watching, reading = login(config, "owner", "owner"), login(config, "owner", "owner")
    # The stream is admitted on claims stamped a minute ago, as any stream older than the proof is.
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(text("update remote_access_authorizations set claims_json="
                          "json_set(claims_json,'$.claims_issued_at',json_extract(claims_json,'$.claims_issued_at')-60)"))

    def stamp():
        with get_cached_sqlite_engine().connect() as conn:
            return conn.execute(text(
                "select json_extract(claims_json,'$.claims_issued_at') from remote_access_authorizations")).scalar_one()

    before = stamp()
    headers = {"Origin": ORIGIN, TEST_REMOTE_ADDR_HEADER: "203.0.113.10",
               "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={watching}"}
    with ui_server.app.test_client().websocket_connect("wss://alex.avibe.bot/api/events", headers=headers) as socket:
        for _ in range(3):
            socket.receive_text()
        listing(client(reading))
        assert stamp() == before  # a Devices read stamps nothing
        identity = remote_access.parse_session_identity(config, reading)
        assert remote_access.resolve_current_authorization(config, identity, require_live=True).current
        assert stamp() > before  # the proof did re-stamp the shared row
        broker.publish("message.new", {"text": "after-live-proof"})
        frame = socket.receive_text()
    assert frame.startswith("event: message.new\n") and "after-live-proof" in frame
