"""Show live admission and delivery with ordinary, isolated signed sessions."""

import asyncio
import json
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest
from starlette.websockets import WebSocketDisconnect

from config import paths
from storage import device_registry, remote_access_authorization_service as auth
from tests.test_remote_authorization_revision import _organization_cookie, _paired_config
from tests.test_ui_show_pages import _create_show_page
from tests.ui_server_test_helpers import permissions_backend_unreachable
from vibe import remote_access as remote, ui_server
from vibe.authorization import context_from_session_payload
from vibe.binding_admission import reset_intent_path
from vibe.show_live_authority import ShowFence
from vibe.sse_broker import broker


@pytest.fixture
def session(tmp_path, monkeypatch):
    permissions_backend_unreachable(monkeypatch)
    config = _paired_config(tmp_path)
    assert remote.binding_is_ready(config)
    _create_show_page("live_test", "private")
    cookie = _organization_cookie(config)

    def backend(*args, **kwargs):
        raise remote.BackendRequestError(403, {"error": "access_denied"})

    monkeypatch.setattr(remote, "_device_json_request", backend)
    return config, cookie


def _other_writer(tmp_path, statements):
    """A separate SQLite writer with no Avibe process, broker or credentials."""
    db = paths.get_sqlite_state_path().resolve()
    assert db.is_relative_to(tmp_path.resolve())
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sqlite3,sys,json; db=sqlite3.connect(sys.argv[1]); "
            "[(db.execute(sql,args)) for sql,args in json.load(sys.stdin)]; db.commit(); db.close()",
            str(db),
        ],
        input=json.dumps(statements),
        text=True,
        check=True,
        timeout=5,
    )


def _dispatch(value="permitted"):
    broker.publish("show.dispatch", {"session_id": "live_test", "event": "turn.chunk", "data": {"text": value}})


async def _stream(fence):
    response = await ui_server._show_events_stream(
        "live_test",
        fence=fence,
        remote=True,
        authorization_context=context_from_session_payload(fence.resolution.payload),
    )
    return response.body_iterator


@pytest.mark.parametrize(
    ("change", "state"),
    [
        ("sid", "invalid_identity"),
        ("subject-cutoff", "invalid_identity"),
        ("binding-cutoff", "invalid_identity"),
        ("retirement", "invalid_identity"),
        ("row-revoked", "revoked"),
        ("role", "changed"),
        ("disabled", "invalid_identity"),
        ("secret", "invalid_identity"),
        ("hostname", "invalid_identity"),
        ("watermark", "revoked"),
        ("reset", "invalid_identity"),
        ("config-error", "unavailable"),
        ("revision-error", "unavailable"),
        ("binding-error", "unavailable"),
        ("row-missing", "unavailable"),
    ],
)
async def test_queued_dispatch_observes_durable_authority(session, tmp_path, change, state):
    config, cookie = session
    host = "alex.avibe.bot"
    if change == "hostname":
        host = "show.example.test"
        remote._replace_active_hostnames(config, [host])
    fence = ShowFence.remote("live_test", cookie, host)
    identity = fence.identity
    iterator = await _stream(fence)
    try:
        assert "connected" in await anext(iterator)
        _dispatch("first")
        assert "first" in await anext(iterator)
        _dispatch("queued-payload")
        await asyncio.sleep(0)
        sid, binding = identity["browser_session_id"], identity["_device_binding"]
        ref = identity["authorization_ref"]
        statements = []
        if change in {"sid", "retirement"}:
            key = (
                auth.REVOKED_BROWSER_SESSION_KEY_PREFIX + sid
                if change == "sid"
                else "remote_access.retired_registry.v1:" + binding
            )
            statements.append(
                ("insert into state_meta(key,value_json,updated_at) values(?,?,?)", [key, str(identity["exp"]), "now"])
            )
        elif change.endswith("-cutoff"):
            key = device_registry._cutoff_key(binding, identity["sub"] if change == "subject-cutoff" else None)
            statements.extend(
                [
                    ("delete from remote_device_sessions where session_id=?", [sid]),
                    (
                        "insert into remote_device_deadlines(key,issued_at,expires_at) values(?,?,?)",
                        [key, identity["iat"], identity["exp"]],
                    ),
                ]
            )
        elif change == "row-revoked":
            statements.append(
                ("update remote_access_authorizations set authorization_state='revoked' where id=?", [ref])
            )
        elif change == "role":
            statements.append(
                (
                    "update remote_access_authorizations set claims_json=json_set(claims_json,'$.vibe_instance_role','viewer') where id=?",
                    [ref],
                )
            )
        elif change in {"disabled", "secret"}:
            if change == "disabled":
                config.remote_access.vibe_cloud.enabled = False
            else:
                config.remote_access.vibe_cloud.session_secret = "replacement-fixture"
            config.save()
        elif change == "hostname":
            hosts = remote._active_hostnames_state_path()
            contents = json.loads(hosts.read_text())
            hosts.write_text(json.dumps({**contents, "active_hostnames": []}))
        elif change == "watermark":
            watermark = remote._authorization_revision_state_path()
            contents = json.loads(watermark.read_text())
            watermark.write_text(json.dumps({**contents, "authorization_revision": 42}))
        elif change == "reset":
            reset_intent_path().touch()
        elif change == "config-error":
            paths.get_config_path().write_text("{")
        elif change == "revision-error":
            remote._authorization_revision_state_path().write_text("{")
        elif change == "binding-error":
            statements.append(
                ("update state_meta set value_json=? where key=?", ["{", auth.INSTANCE_BINDING_STATE_META_KEY])
            )
        else:
            statements.append(("delete from remote_access_authorizations where id=?", [ref]))
        if statements:
            _other_writer(tmp_path, statements)
        terminal = await asyncio.wait_for(anext(iterator), 1)
        assert "queued-payload" not in terminal
        assert f'"state":"{state}"' in terminal
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)
    finally:
        await iterator.aclose()


async def test_broker_routes_before_queue_and_unchanged_delivery_resolves_once(session, monkeypatch):
    config, cookie = session
    resolves = Mock(wraps=remote.resolve_current_authorization)
    monkeypatch.setattr(remote, "resolve_current_authorization", resolves)
    fence = ShowFence.remote("live_test", cookie, "alex.avibe.bot")
    before = broker.subscriber_count()
    iterator = await _stream(fence)
    whole, queue = broker.subscribe()
    try:
        assert "connected" in await anext(iterator)
        reads = Mock(wraps=fence._read)
        monkeypatch.setattr(fence, "_read", reads)
        for i in range(1000):
            kind = ("show.dispatch", "show.event", "message.new")[i % 3]
            broker.publish(kind, {"session_id": "other"} if i % 2 else {})
            assert (await queue.get())[0] == kind
        assert reads.call_count == 0
        # An unchanged watermark refreshed by the heartbeat is not a changed role.
        remote._replace_authorization_revision(config, 41)
        for index in range(3):
            _dispatch(f"delivery-{index}")
            assert f"delivery-{index}" in await anext(iterator)
        assert reads.call_count == 3
        assert resolves.call_count == 1
    finally:
        await iterator.aclose()
        broker.unsubscribe(whole)
    assert broker.subscriber_count() == before


@pytest.mark.parametrize("deadline", ["cookie", "organization-idle", "claims", "watermark-grace"])
async def test_authority_deadlines_stop_or_revalidate_on_the_delivery_boundary(
    session, tmp_path, monkeypatch, deadline
):
    config, cookie = session
    identity = remote.parse_session_identity(config, cookie)
    issued = identity["iat"]
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    if deadline in {"cookie", "organization-idle"}:
        # Released Personal cookies can outlive the Organization idle limit.
        signed = json.loads(remote.urllib.parse.unquote(cookie.rsplit(".", 1)[0]))
        signed["exp"] = issued + (10 if deadline == "cookie" else 20 * 86400)
        cookie = remote._encode_session_cookie(config.remote_access.vibe_cloud.session_secret, signed)
    resolves = Mock(wraps=remote.resolve_current_authorization)
    monkeypatch.setattr(remote, "resolve_current_authorization", resolves)
    fence = ShowFence.remote("live_test", cookie, "alex.avibe.bot")
    frames = await _stream(fence)
    try:
        assert "connected" in await anext(frames)
        if deadline == "watermark-grace":
            clock[0] = issued + 62
            _dispatch("during-grace")
            assert "during-grace" in await anext(frames)
            assert resolves.call_count == 2
            clock[0] = issued + 6 * 3600 + 1
            expected = "unavailable"
        elif deadline == "claims":
            clock[0] = issued + 12 * 3600
            remote._replace_authorization_revision(config, 41)
            expected = "revoked"  # the stubbed current authority denies the due refresh
        else:
            clock[0] = issued + (10 if deadline == "cookie" else 7 * 86400)
            expected = "invalid_identity"
        _dispatch("after-deadline")
        assert f'"state":"{expected}"' in await anext(frames)
        assert resolves.call_count == {"watermark-grace": 3, "claims": 2}.get(deadline, 1)
    finally:
        await frames.aclose()


async def test_same_role_refresh_stays_live_but_binding_generation_requires_reconnect(session, tmp_path):
    _, cookie = session
    fence = ShowFence.remote("live_test", cookie, "alex.avibe.bot")
    frames = await _stream(fence)
    try:
        assert "connected" in await anext(frames)
        _other_writer(
            tmp_path,
            [
                (
                    "update remote_access_authorizations set claims_json=json_set(claims_json,'$.claims_issued_at',?) where id=?",
                    [fence.identity["iat"] - 1, fence.identity["authorization_ref"]],
                )
            ],
        )
        _dispatch("same-role")
        assert "same-role" in await anext(frames)
        _other_writer(
            tmp_path,
            [
                (
                    "update state_meta set value_json=json_set(value_json,'$.generation',json_extract(value_json,'$.generation')+1) where key=?",
                    [auth.INSTANCE_BINDING_STATE_META_KEY],
                )
            ],
        )
        _dispatch("next-generation")
        assert '"state":"changed"' in await anext(frames)
    finally:
        await frames.aclose()


async def test_two_connections_for_one_session_both_stop_while_another_survives(session, tmp_path):
    config, cookie = session
    other = _organization_cookie(config)
    fences = [ShowFence.remote("live_test", value, "alex.avibe.bot") for value in (cookie, cookie, other)]
    frames = [await _stream(fence) for fence in fences]
    try:
        for stream in frames:
            assert "connected" in await anext(stream)
        ident = fences[0].identity
        _other_writer(
            tmp_path,
            [
                (
                    "insert into state_meta(key,value_json,updated_at) values(?,?,?)",
                    [auth.REVOKED_BROWSER_SESSION_KEY_PREFIX + ident["browser_session_id"], str(ident["exp"]), "now"],
                )
            ],
        )
        _dispatch("still-current")
        for stream in frames[:2]:
            assert "invalid_identity" in await anext(stream)
        assert "still-current" in await anext(frames[2])
    finally:
        for stream in frames:
            await stream.aclose()


async def test_private_hmr_idle_uses_only_witness_until_authority_is_unavailable(session, monkeypatch):
    from aiohttp import web
    from tests.test_show_hmr_proxy import Browser, Runtime, upstream_server
    from core.show_runtime import set_show_runtime_manager_for_tests

    _, cookie = session
    resolves = Mock(wraps=remote.resolve_current_authorization)
    monkeypatch.setattr(remote, "resolve_current_authorization", resolves)
    monkeypatch.setattr(ui_server, "_AUTHORIZATION_REVISION_RECHECK_SECONDS", 0.05)
    baseline = broker.subscriber_count()

    async def serve(request):
        ws = web.WebSocketResponse(protocols=["vite-hmr"])
        await ws.prepare(request)
        async for _ in ws:
            pytest.fail("unexpected HMR command")
        return ws

    async with upstream_server(serve) as url:
        set_show_runtime_manager_for_tests(Runtime(url))
        client = Browser("/show/live_test/__vite_hmr")
        client.socket.scope.update(
            scheme="wss",
            client=("203.0.113.1", 5001),
            headers=[
                (b"host", b"alex.avibe.bot"),
                (b"origin", b"https://alex.avibe.bot"),
                (b"cookie", f"{remote.SESSION_COOKIE_NAME}={cookie}".encode()),
                (b"sec-websocket-protocol", b"vite-hmr"),
            ],
        )
        task = asyncio.create_task(ui_server.show_runtime_hmr_websocket(client.socket, "live_test"))
        try:
            assert (await client.receive())["type"] == "websocket.accept"
            broker.publish("authorization.changed", {"resource_kinds": ["agent"]})
            await asyncio.sleep(0.12)
            assert not task.done()
            assert resolves.call_count == 1
            remote._authorization_revision_state_path().write_text("{")
            assert (await client.receive())["code"] == 4503
            await asyncio.wait_for(task, 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            set_show_runtime_manager_for_tests(None)
    assert broker.subscriber_count() == baseline


def test_event_socket_uses_its_own_browser_session_and_releases_subscriber(session, tmp_path):
    config, cookie = session
    other = _organization_cookie(config)
    identity = remote.parse_session_identity(config, cookie)
    baseline = broker.subscriber_count()
    client = ui_server.app.test_client()
    url = "wss://alex.avibe.bot/show/live_test/__show/events?stream=1"

    def connect(value):
        return client.websocket_connect(
            url, headers={"Origin": "https://alex.avibe.bot", "Cookie": f"{remote.SESSION_COOKIE_NAME}={value}"}
        )

    # Exercise the actual socket transport, including its terminal close code.
    with connect(cookie) as ws:
        assert "connected" in ws.receive_text()
        _other_writer(
            tmp_path,
            [
                (
                    "insert into state_meta(key,value_json,updated_at) values(?,?,?)",
                    [
                        auth.REVOKED_BROWSER_SESSION_KEY_PREFIX + identity["browser_session_id"],
                        str(identity["exp"]),
                        "now",
                    ],
                )
            ],
        )
        _dispatch()
        assert "invalid_identity" in ws.receive_text()
        with pytest.raises(WebSocketDisconnect) as error:
            ws.receive_text()
        assert error.value.code == 4401
    with connect(other) as ws:
        assert "connected" in ws.receive_text()
        _dispatch()
        assert "permitted" in ws.receive_text()
    assert broker.subscriber_count() == baseline
