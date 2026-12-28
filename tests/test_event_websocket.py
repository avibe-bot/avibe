import asyncio
import contextlib
import logging
import time

import pytest
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from tests.test_ui_session_stream import isolated_state  # noqa: F401
from vibe.event_websocket import stream_event_response
from vibe.ui_compat import TEST_REMOTE_ADDR_HEADER


@pytest.mark.asyncio
async def test_stream_end_and_client_message_have_one_close_owner():
    close_started = asyncio.Event()
    connected = False
    sent = []
    released = []

    async def receive():
        nonlocal connected
        if not connected:
            connected = True
            return {"type": "websocket.connect"}
        await close_started.wait()
        return {"type": "websocket.receive", "text": "unexpected publish"}

    async def send(message):
        sent.append(message)
        if message["type"] == "websocket.close":
            close_started.set()
            # Let a pending receive finish while the close is in flight.
            await asyncio.sleep(0)

    async def frames():
        try:
            yield ": connected\n\n"
        finally:
            released.append(True)

    async def response():
        return StreamingResponse(frames(), media_type="text/event-stream")

    socket = WebSocket({"type": "websocket", "path": "/events"}, receive, send)
    await stream_event_response(socket, response)
    assert [message for message in sent if message["type"] == "websocket.close"] == [
        {"type": "websocket.close", "code": 1000, "reason": ""},
    ]
    assert released == [True]


@pytest.mark.asyncio
async def test_send_disconnect_does_not_close_an_already_disconnected_socket():
    incoming = asyncio.Queue()
    incoming.put_nowait({"type": "websocket.connect"})
    sent = []
    released = []

    async def send(message):
        sent.append(message)
        if message["type"] == "websocket.send":
            raise OSError("peer disconnected")

    async def frames():
        try:
            yield ": connected\n\n"
        finally:
            released.append(True)

    async def response():
        return StreamingResponse(frames(), media_type="text/event-stream")

    socket = WebSocket({"type": "websocket", "path": "/events"}, incoming.get, send)
    await stream_event_response(socket, response)
    assert [message["type"] for message in sent] == ["websocket.accept", "websocket.send"]
    assert released == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["before", "during", "together", "transport-first", "send-error", "reader-error", "cancel"])
async def test_event_socket_close_race_releases_subscription_and_joins_workers(order):
    from vibe.sse_broker import SSEBroker

    broker = SSEBroker()
    incoming = asyncio.Queue()
    incoming.put_nowait({"type": "websocket.connect"})
    started = asyncio.Event()
    sent = []
    failure = RuntimeError("unrelated failure")

    async def receive():
        message = await incoming.get()
        if order == "reader-error" and message["type"] == "websocket.disconnect":
            raise failure
        return message

    async def disconnect():
        incoming.put_nowait({"type": "websocket.disconnect"})
        # Complete this frame even if the reader cancels the writer.
        with pytest.raises(asyncio.CancelledError):
            await asyncio.Future()

    async def send(message):
        sent.append(message["type"])
        if message["type"] != "websocket.send":
            return
        if order == "transport-first":
            raise RuntimeError("Unexpected ASGI message 'websocket.send', after sending 'websocket.close'.")
        if order == "cancel":
            started.set()
            await asyncio.Future()
        await disconnect()
        if order == "during":
            raise RuntimeError("Unexpected ASGI message 'websocket.send', after sending 'websocket.close' "
                               "or response already completed.")
        if order == "send-error":
            raise failure

    async def frames():
        sub_id, _ = broker.subscribe()
        try:
            if order == "before":
                await disconnect()
            yield ": connected\n\n"
        finally:
            broker.unsubscribe(sub_id)

    async def response():
        return StreamingResponse(frames(), media_type="text/event-stream")

    socket = WebSocket({"type": "websocket", "path": "/events"}, receive, send)
    baseline = asyncio.all_tasks()
    connection = asyncio.create_task(stream_event_response(socket, response))
    try:
        if order == "cancel":
            await asyncio.wait_for(started.wait(), 2)
            connection.cancel()
            with pytest.raises(asyncio.CancelledError):
                await connection
        elif order in ("send-error", "reader-error"):
            with pytest.raises(Exception) as caught:
                await asyncio.wait_for(connection, 2)
            assert caught.value.exceptions == (failure,)
        else:
            await asyncio.wait_for(connection, 2)
    finally:
        assert broker.subscriber_count() == 0
        assert not asyncio.all_tasks() - baseline
    assert sent == (["websocket.accept"] if order == "before" else ["websocket.accept", "websocket.send"])


def test_socket_delivers_same_generator_frames_and_releases_it_on_close():
    app = FastAPI()
    released = []

    async def frames():
        try:
            yield ": connected\n\n"
            yield 'id: e1\nevent: show.event\ndata: {"text":"中文"}\n\n'
            await asyncio.Event().wait()
        finally:
            released.append(True)

    @app.websocket("/events")
    async def events(socket: WebSocket):
        async def response():
            return StreamingResponse(frames(), media_type="text/event-stream")

        await stream_event_response(socket, response)

    with TestClient(app).websocket_connect("/events") as socket:
        assert socket.receive_text() == ": connected\n\n"
        assert '"text":"中文"' in socket.receive_text()
    assert released == [True]


@pytest.mark.parametrize("status", [200, 302, 401, 403, 404, 503])
def test_non_stream_response_never_becomes_a_socket_subscription(status):
    app = FastAPI()

    @app.websocket("/events")
    async def events(socket: WebSocket):
        async def response():
            return JSONResponse({"error": "not a subscription"}, status_code=status)

        await stream_event_response(socket, response)

    with pytest.raises(WebSocketDisconnect) as error:
        with TestClient(app).websocket_connect("/events"):
            pytest.fail("Non-stream response was accepted")
    assert error.value.code == (1011 if status >= 500 else 1008)


@pytest.mark.parametrize("path", ["/api/events", "/show/page/__show/events?stream=1", "/p/share/__show/events?stream=1"])
def test_real_event_endpoints_require_exact_origin(monkeypatch, tmp_path, path):
    from vibe import ui_server

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    for origin in (None, "http://evil.test", "http://127.0.0.1:7777", "https://127.0.0.1"):
        headers = {"Origin": origin} if origin else {}
        with pytest.raises(WebSocketDisconnect) as error:
            with ui_server.app.test_client().websocket_connect(f"ws://127.0.0.1{path}", headers=headers):
                pytest.fail("Cross-origin socket was accepted")
        assert error.value.code == 1008


def test_workbench_socket_runs_http_hooks_and_unsubscribes(monkeypatch, isolated_state):  # noqa: F811
    from vibe import ui_server
    from vibe.sse_broker import broker
    from vibe.ui_compat import request

    observed = []

    def observe():
        observed.append((request.method, request.path, request.args.get("after_id"), request.headers.get("x-avibe-page")))

    monkeypatch.setattr(ui_server.app, "_before_request_handlers", [
        *ui_server.app._before_request_handlers, observe,
    ])
    before = broker.subscriber_count()
    with ui_server.app.test_client().websocket_connect(
        "ws://127.0.0.1/api/events?after_id=cursor",
        headers={"Origin": "http://127.0.0.1", TEST_REMOTE_ADDR_HEADER: "127.0.0.1", "X-Avibe-Page": "idle"},
    ) as socket:
        assert socket.receive_text() == ": stream connected\n\n"
        assert "event: connected" in socket.receive_text()
        assert broker.subscriber_count() == before + 1
        assert "bridge.status" in socket.receive_text()
        broker.publish("inbox.session.updated", {"session_id": "ses_words", "rows": ["first", {"note": "\udc82\ud83d\ude00"}, "last"]})
        assert '"rows":["first",{"note":"�😀"},"last"]' in socket.receive_text()
    assert observed == [("GET", "/api/events", "cursor", None)]
    assert broker.subscriber_count() == before


def test_workbench_socket_preserves_http_denial(monkeypatch, tmp_path):
    from vibe import ui_server

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(ui_server.app, "_before_request_handlers", [
        *ui_server.app._before_request_handlers,
        lambda: JSONResponse({"error": "instance_access_forbidden"}, status_code=403),
    ])
    with pytest.raises(WebSocketDisconnect) as error:
        with ui_server.app.test_client().websocket_connect("ws://127.0.0.1/api/events", headers={"Origin": "http://127.0.0.1", TEST_REMOTE_ADDR_HEADER: "127.0.0.1"}):
            pytest.fail("Denied HTTP context became a WS subscription")
    assert error.value.code == 1008


def test_subscription_rejects_client_messages_and_releases_broker(monkeypatch, tmp_path):
    from vibe import ui_server
    from vibe.sse_broker import broker

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    before = broker.subscriber_count()
    with ui_server.app.test_client().websocket_connect(
        "ws://127.0.0.1/api/events",
        headers={"Origin": "http://127.0.0.1", TEST_REMOTE_ADDR_HEADER: "127.0.0.1"},
    ) as socket:
        for _ in range(3):
            socket.receive_text()
        socket.send_text('{"type":"publish"}')
        with pytest.raises(WebSocketDisconnect) as error:
            socket.receive_text()
        assert error.value.code == 1008
    assert broker.subscriber_count() == before


def test_remote_viewer_filtering_and_live_session_revocation(monkeypatch, tmp_path):
    from tests.test_remote_authorization_revision import _paired_config, _organization_claims
    from vibe import remote_access, ui_server
    from vibe.sse_broker import broker

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _paired_config(tmp_path)
    cookie = remote_access.make_session_cookie(
        config, "viewer@example.com", "viewer-1",
        session_claims=_organization_claims(config, role="viewer"),
    )
    identity = remote_access.parse_session_identity(config, cookie)
    assert identity is not None
    headers = {
        "Origin": "https://alex.avibe.bot",
        "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={cookie}",
        TEST_REMOTE_ADDR_HEADER: "203.0.113.10",
    }
    before = broker.subscriber_count()
    with ui_server.app.test_client().websocket_connect("wss://alex.avibe.bot/api/events", headers=headers) as socket:
        for _ in range(3):
            socket.receive_text()
        broker.publish("vaults.updated", {"secret_name": "hidden-secret"})
        broker.publish("authorization.changed", {"project_ids": ["hidden-project"]})
        frame = socket.receive_text()
        assert "event: authorization.changed" in frame
        assert "hidden-project" not in frame
        assert "hidden-secret" not in frame
        assert remote_access.revoke_browser_session(identity)
        broker.publish("authorization.changed", {"project_ids": []})
        frame = socket.receive_text()
        assert "event: remote.authorization" in frame
        with pytest.raises(WebSocketDisconnect):
            socket.receive_text()
    assert broker.subscriber_count() == before
    # The same signed cookie cannot re-enter by either transport.
    with pytest.raises(WebSocketDisconnect):
        with ui_server.app.test_client().websocket_connect("wss://alex.avibe.bot/api/events", headers=headers):
            pytest.fail("Revoked session reconnected")


@pytest.mark.parametrize("public", [False, True])
def test_show_socket_replays_after_cursor_and_preserves_session_boundary(monkeypatch, tmp_path, public):
    from core.show_session_events import ShowSessionEventStore
    from tests.test_ui_show_pages import _create_agent_session, _create_show_page
    from tests.ui_server_test_helpers import _save_config
    from vibe import ui_server
    from vibe.sse_broker import broker

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _save_config(tmp_path)
    _create_agent_session("ses_socket")
    share_id = _create_show_page("ses_socket", "public" if public else "private")
    store = ShowSessionEventStore()
    try:
        for index in range(3):
            store.append("ses_socket", {
                "id": f"show_evt_{index}", "type": "assistant.mark.created",
                "mark": {"target": "title", "body": f"note {index}", "createdAt": "2026-11-27T01:00:00Z"},
            })
    finally:
        store.close()
    path = f"/p/{share_id}" if public else "/show/ses_socket"
    before = broker.subscriber_count()
    with ui_server.app.test_client().websocket_connect(
        f"ws://127.0.0.1{path}/__show/events?stream=1&after_id=show_evt_0",
        headers={"Origin": "http://127.0.0.1", TEST_REMOTE_ADDR_HEADER: "127.0.0.1"},
    ) as socket:
        assert socket.receive_text() == ": show events connected\n\n"
        assert "id: show_evt_1" in socket.receive_text()
        assert "id: show_evt_2" in socket.receive_text()
        broker.publish("show.dispatch", {"session_id": "another_session", "event": "turn.chunk", "data": {"text": "hidden"}})
        broker.publish("show.dispatch", {"session_id": "ses_socket", "event": "turn.chunk",
                                         "data": {"text": ["first", "visible\ud800\ud83d\ude00", "last"]}})
        frame = socket.receive_text()
        assert '["first", "visible�😀", "last"]' in frame
        assert "hidden" not in frame
    assert broker.subscriber_count() == before


def test_session_capability_is_only_advertised_after_admission(monkeypatch, tmp_path):
    from tests.test_remote_authorization_revision import _paired_config, _organization_cookie
    from vibe import remote_access, ui_server

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _paired_config(tmp_path)
    client = ui_server.app.test_client()
    local = client.get("/api/session", base_url="http://127.0.0.1").get_json()
    assert local["event_stream_transport"] == "websocket-sse-v1"
    denied = client.get("/api/session", base_url="https://alex.avibe.bot").get_json()
    assert denied["authenticated"] is False
    assert "event_stream_transport" not in denied
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, _organization_cookie(config), domain="alex.avibe.bot")
    admitted = client.get("/api/session", base_url="https://alex.avibe.bot").get_json()
    assert admitted["authenticated"] is True
    assert admitted["event_stream_transport"] == "websocket-sse-v1"


# Opening and receiving a subscribed frame have separate deadlines.
_DIRECT_WS_OPEN_TIMEOUT_SECONDS = 10


async def test_event_socket_over_real_direct_ingress_keeps_remote_admission(monkeypatch, tmp_path, caplog):
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus
    from tests.test_direct_ingress import AsyncioByteStream, HOSTNAME, _client_context, _connect, _running
    from tests.ui_server_test_helpers import _save_config, remote_session_cookie
    from vibe import remote_access, ui_server

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path)
    cookie = remote_session_cookie(config, "owner@example.com", "owner-1")
    streams = []
    stages = {}
    stage_names = ("scope", "connect_received", "before_done", "stream_returned", "factory_returned",
                   "fence_returned", "accept_called", "accept_sent")

    fed = {}
    listener_reader = None
    relay_queued = 0

    def mark(stage):
        stages.setdefault(stage, time.monotonic())

    feed_data = asyncio.StreamReader.feed_data

    def observed_feed(reader, data):
        feed_data(reader, data)
        fed[reader] = fed.get(reader, 0) + len(data)

    open_connection = asyncio.open_connection

    async def observed_connection(host, port, **kwargs):
        nonlocal listener_reader
        reader, writer = await open_connection(host, port, **kwargs)
        if (host, port) == harness.ingress.address:
            listener_reader = reader
            write = writer.write

            def observed_write(data):
                nonlocal relay_queued
                write(data)
                relay_queued += len(data)  # queued on the inner connection, not acknowledged

            monkeypatch.setattr(writer, "write", observed_write)
        return reader, writer

    async def observed_app(scope, receive, send):
        if not tracing or scope["type"] != "websocket":
            return await ui_server.app(scope, receive, send)
        mark("scope")

        async def observed_receive():
            message = await receive()
            if message["type"] == "websocket.connect":
                mark("connect_received")
            return message

        async def observed_send(message):
            if message["type"] != "websocket.accept":
                return await send(message)
            mark("accept_called")
            await send(message)
            mark("accept_sent")

        await ui_server.app(scope, observed_receive, observed_send)

    dispatch = ui_server.app.dispatch_native_request

    async def observed_dispatch(request, handler, **kwargs):
        async def after_admission():
            mark("before_done")  # dispatch calls the handler only after every before hook passed
            response = await handler()  # includes the remote session's address receipt
            mark("stream_returned")
            return response

        response = await dispatch(request, after_admission, **kwargs)
        mark("factory_returned")  # includes all after hooks
        return response

    from vibe.show_live_authority import InstanceStreamFence

    check = InstanceStreamFence.check

    async def observed_check(fence):
        await check(fence)
        mark("fence_returned")  # first check is before accept, later checks guard frames

    class ObservedStream(AsyncioByteStream):
        last_read = last_write = None

        def __init__(self, reader, writer):
            super().__init__(reader, writer)
            streams.append(self)

        async def read(self, max_bytes):
            data = await super().read(max_bytes)
            if data:
                self.last_read = time.monotonic()
            return data

        async def write(self, data):
            self.last_write = time.monotonic()
            await super().write(data)

    tracing = False
    async with _running(observed_app, tmp_path, stream_factory=ObservedStream) as harness:
        async def subscribe(cookie_value):
            status = None
            opened = False
            started = last_tick = time.monotonic()
            max_gap = 0.0
            first_stream, first_record = len(streams), len(caplog.records)

            async def heartbeat():
                nonlocal last_tick, max_gap
                while True:
                    await asyncio.sleep(0.1)
                    now = time.monotonic()
                    max_gap = max(max_gap, now - last_tick)
                    last_tick = now

            tick = asyncio.create_task(heartbeat())
            try:
                with caplog.at_level(logging.INFO, logger="uvicorn.error"):
                    context = _client_context(harness.certificate.cafile)
                    # Only the plaintext CONNECT is blocking. From the TLS handshake
                    # onwards one asyncio transport owns both reads and writes.
                    status, sock = await asyncio.to_thread(_connect, harness.transport_port)
                    if status != 200:
                        sock.close()
                        raise AssertionError(f"CONNECT returned {status}")
                    async with connect(
                        f"wss://{HOSTNAME}/api/events", sock=sock,
                        ssl=context, server_hostname=HOSTNAME,
                        origin=f"https://{HOSTNAME}", proxy=None, open_timeout=_DIRECT_WS_OPEN_TIMEOUT_SECONDS,
                        additional_headers={"Cookie": f"{remote_access.SESSION_COOKIE_NAME}={cookie_value}"},
                    ) as socket:
                        opened = True
                        assert await asyncio.wait_for(socket.recv(), 2) == ": stream connected\n\n"
                        return await asyncio.wait_for(socket.recv(), 2)
            except Exception as exc:
                expected_403 = not cookie_value and isinstance(exc, InvalidStatus) and exc.response.status_code == 403
                if not opened and not expected_403:
                    stream = streams[first_stream] if len(streams) > first_stream else None

                    def traffic(count, timestamp):
                        return f"{count}B@+{timestamp - started:.3f}s" if timestamp is not None else "0B@never"

                    # Only allowlisted outcomes, counts and times; never log frames or headers.
                    admission = "not_logged"
                    for record in caplog.records[first_record:]:
                        if record.name == "uvicorn.error" and '"WebSocket /api/events"' in record.getMessage():
                            admission = "accepted" if "[accepted]" in record.getMessage() else "rejected"
                    rx = traffic(stream.bytes_read, stream.last_read) if stream else "0B@never"
                    tx = traffic(stream.bytes_written, stream.last_write) if stream else "0B@never"
                    server = "".join(
                        f" {name}=" + (f"+{stages[name] - started:.3f}s" if name in stages else "not_seen")
                        for name in stage_names if tracing
                    )
                    if tracing:
                        server += (f" outer_fed={fed.get(stream._reader, 0) if stream else 0}B"
                                   f" relay_queued={relay_queued}B listener_fed={fed.get(listener_reader, 0)}B")
                    print(
                        f"direct-ws handshake attempt={'authenticated' if cookie_value else 'anonymous'} "
                        f"connect={status} transport_rx={rx} transport_tx={tx} admission={admission} "
                        f"max_loop_gap={max(max_gap, time.monotonic() - last_tick):.3f}s{server}"
                    )
                raise
            finally:
                tick.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await tick

        with pytest.raises(InvalidStatus) as error:
            await subscribe("")
        assert error.value.response.status_code == 403
        tracing = True
        monkeypatch.setattr(asyncio.StreamReader, "feed_data", observed_feed)
        monkeypatch.setattr(asyncio, "open_connection", observed_connection)
        monkeypatch.setattr(ui_server.app, "dispatch_native_request", observed_dispatch)
        monkeypatch.setattr(InstanceStreamFence, "check", observed_check)
        frame = await subscribe(cookie)
        assert '"via":"direct"' in frame


def test_workbench_socket_advertises_ping_and_answers_rate_limited_ping(monkeypatch, tmp_path):
    from vibe import event_websocket, ui_server
    from vibe.sse_broker import broker

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    clock = [100.0]
    monkeypatch.setattr(event_websocket, "_now", lambda: clock[0])

    # Legacy HTTP SSE cannot receive client frames, so it must not advertise ping.
    assert '"ping":true' not in ui_server._workbench_event_connected_frame(1)
    assert '"ping":true' in ui_server._workbench_event_connected_frame(1, ping=True)

    before = broker.subscriber_count()
    with ui_server.app.test_client().websocket_connect(
        "ws://127.0.0.1/api/events",
        headers={"Origin": "http://127.0.0.1", TEST_REMOTE_ADDR_HEADER: "127.0.0.1"},
    ) as socket:
        assert socket.receive_text() == ": stream connected\n\n"
        connected = socket.receive_text()
        assert "event: connected" in connected
        assert '"ping":true' in connected
        assert "workbench.events.bridge.status" in socket.receive_text()

        # First literal "ping" is answered immediately with a heartbeat frame.
        socket.send_text("ping")
        reply = socket.receive_text()
        assert reply.startswith("event: heartbeat\n")
        assert '"interval_ms":' in reply

        # A second "ping" inside the 1s rate-limit window is silently ignored:
        # publish two ordered marker events and assert neither is preceded or
        # interleaved by an extra heartbeat reply.
        clock[0] += 0.2
        socket.send_text("ping")
        broker.publish("projects.changed", {})
        broker.publish("bots.changed", {"handle": "marker"})
        first_marker = socket.receive_text()
        second_marker = socket.receive_text()
        assert "event: projects.changed" in first_marker
        assert "event: bots.changed" in second_marker

        # Once the rate-limit interval elapses, "ping" is answered again.
        clock[0] += 1.0
        socket.send_text("ping")
        second_reply = socket.receive_text()
        assert second_reply.startswith("event: heartbeat\n")
    assert broker.subscriber_count() == before


@pytest.mark.asyncio
async def test_pre_accept_ping_is_ignored_without_sending():
    allow_response = asyncio.Event()
    incoming = asyncio.Queue()
    incoming.put_nowait({"type": "websocket.connect"})
    incoming.put_nowait({"type": "websocket.receive", "text": "ping"})
    sent = []
    clock = [10.0]

    async def frames():
        yield ": connected\n\n"
        incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})

    async def response():
        await allow_response.wait()
        return StreamingResponse(frames(), media_type="text/event-stream")

    async def send(message):
        sent.append(message)

    socket = WebSocket({"type": "websocket", "path": "/api/events"}, incoming.get, send)
    task = asyncio.create_task(
        stream_event_response(
            socket,
            response,
            allow_ping=True,
            clock=lambda: clock[0],
        )
    )
    # Yield so wait_for_disconnect consumes the pre-accept "ping" while
    # send_response is still parked before websocket.accept().
    for _ in range(5):
        await asyncio.sleep(0)
    assert sent == []
    allow_response.set()
    await task
    assert [m["type"] for m in sent[:2]] == ["websocket.accept", "websocket.send"]
    assert sent[1]["text"] == ": connected\n\n"
    assert not any(
        m["type"] == "websocket.send" and "event: heartbeat" in m.get("text", "")
        for m in sent
    )


@pytest.mark.parametrize("payload", ["PING", "ping ", "x" * 20, '{"type":"ping"}', b"ping"])
def test_ping_enabled_socket_still_rejects_other_frames_with_1008(monkeypatch, tmp_path, payload):
    from vibe import ui_server
    from vibe.sse_broker import broker

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    before = broker.subscriber_count()
    with ui_server.app.test_client().websocket_connect(
        "ws://127.0.0.1/api/events",
        headers={"Origin": "http://127.0.0.1", TEST_REMOTE_ADDR_HEADER: "127.0.0.1"},
    ) as socket:
        for _ in range(3):
            socket.receive_text()
        if isinstance(payload, bytes):
            socket.send_bytes(payload)
        else:
            socket.send_text(payload)
        with pytest.raises(WebSocketDisconnect) as error:
            socket.receive_text()
        assert error.value.code == 1008
    assert broker.subscriber_count() == before


def test_show_socket_still_rejects_ping_with_1008(monkeypatch, tmp_path):
    from tests.test_ui_show_pages import _create_agent_session, _create_show_page
    from tests.ui_server_test_helpers import _save_config
    from vibe import ui_server
    from vibe.sse_broker import broker

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _save_config(tmp_path)
    _create_agent_session("ses_ping")
    _create_show_page("ses_ping", "private")
    before = broker.subscriber_count()
    with ui_server.app.test_client().websocket_connect(
        "ws://127.0.0.1/show/ses_ping/__show/events?stream=1",
        headers={"Origin": "http://127.0.0.1", TEST_REMOTE_ADDR_HEADER: "127.0.0.1"},
    ) as socket:
        assert socket.receive_text() == ": show events connected\n\n"
        socket.send_text("ping")
        with pytest.raises(WebSocketDisconnect) as error:
            socket.receive_text()
        assert error.value.code == 1008
    assert broker.subscriber_count() == before
