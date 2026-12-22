"""Request work that should not scale with hook count or repeat on a warm bootstrap."""

import asyncio
import copy
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from starlette.requests import Request

from config import paths
from config.v2_config import V2Config
from core.vibe_agents import VibeAgentStore
from storage import agent_session_rows, state_switches
from storage.db import get_cached_sqlite_engine
from tests.test_bot_instance_access import call, installed_state, signed_client  # noqa: F401 -- signed Bot fixture
from tests.test_ui_project_access import REMOTE_ORIGIN, _save_config, _setup_state
from vibe import internal_client, ui_compat, ui_server


@pytest.mark.asyncio
async def test_native_request_hooks_keep_context_headers_and_error_status(monkeypatch):
    _save_config()
    hops = []
    run = ui_compat.run_in_threadpool

    async def record(fn, *args, **kwargs):
        hops.append(fn.__name__)
        return await run(fn, *args, **kwargs)

    monkeypatch.setattr(ui_compat, "run_in_threadpool", record)
    path = "/api/remote-access/claims"
    scope = ui_compat._build_scope("GET", f"http://localhost{path}", {})
    scope["client"] = ("127.0.0.1", 50000)
    incoming = Request(scope)

    async def fail():
        assert ui_server.g.authorization_context.is_instance_owner
        incoming.state.public_show_representation_varies = True
        incoming.state.public_show_representation_varies_cookie = True
        ui_server.g.remote_request_via = "direct"
        raise RuntimeError("test failure")

    response = await ui_server.app.dispatch_native_request(incoming, fail, parse_json=False)
    assert response.status_code == 500
    headers = response.headers
    assert headers["cache-control"] == "no-store"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["x-avibe-via"] == "direct"
    assert headers["vary"] == "Accept, Sec-Fetch-Dest, Sec-Fetch-Mode, User-Agent, Cookie"
    assert headers["server-timing"] == f"app;dur={headers['x-vibe-request-ms']}"
    assert float(headers["x-vibe-request-ms"]) >= 0
    assert "SameSite=Strict" in headers["set-cookie"]
    assert len(hops) <= 6, hops  # five blocking hooks plus the exception handler


def test_cookie_guard_reads_current_network_without_copying_config(monkeypatch):
    config = _save_config()
    client = ui_server.app.test_client()
    copies = []
    original = copy.deepcopy

    def observe(obj, *args, **kwargs):
        if isinstance(obj, V2Config):
            copies.append(True)
        return original(obj, *args, **kwargs)

    monkeypatch.setattr(copy, "deepcopy", observe)
    response = client.get("/api/csrf-token", base_url="http://localhost")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    url = "/api/sessions/missing/bootstrap"
    response = client.get(url, base_url=REMOTE_ORIGIN)
    assert response.status_code == 401 and response.get_json()["error"] == "remote_access_login_required"
    assert not copies
    with pytest.raises(AttributeError):
        V2Config.read_network().remote_access.vibe_cloud.enabled = False
    detached = V2Config.load()
    detached.remote_access.vibe_cloud.enabled = False
    assert V2Config.read_network().remote_access.vibe_cloud.enabled
    config.remote_access.vibe_cloud.public_url = "https://other.example.com"
    config.save()
    response = client.get(url, base_url=REMOTE_ORIGIN)
    assert response.status_code == 503 and response.get_json()["error"] == "remote_access_host_mismatch"


def test_bootstrap_overlaps_only_after_session_access(monkeypatch, tmp_path):
    from storage import messages_service
    from tests.test_ui_project_access import _get, _remote_client

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    owner = ui_server.app.test_client()
    viewer = _remote_client(config, role="viewer", email="alice@example.com")
    started = threading.Event()
    calls = []

    async def turn_state(sid):
        calls.append(sid)
        started.set()
        return {"body": {"foreground": "idle"}}

    original = messages_service.list_session_messages

    def read(*args, **kwargs):
        assert started.wait(3), "message read waited for serial controller dispatch"
        return original(*args, **kwargs)

    monkeypatch.setattr(internal_client, "turn_state", turn_state)
    monkeypatch.setattr(messages_service, "list_session_messages", read)
    assert owner.get("/api/sessions/missing/bootstrap", base_url="http://localhost").status_code == 404
    assert _get(viewer, f"/api/sessions/{ids['session_b']}/bootstrap").status_code in (403, 404)
    assert not calls
    assert owner.get(f"/api/sessions/{ids['session_a']}/bootstrap", base_url="http://localhost").status_code == 200
    assert calls == [ids["session_a"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["read", "ipc", "cancel"])
async def test_bootstrap_drains_both_operations_before_propagating(monkeypatch, failure):
    loop = asyncio.get_running_loop()
    reading = asyncio.Event()
    release = threading.Event()
    read_done = threading.Event()
    ipc_done = asyncio.Event()
    read_error = sqlite3.OperationalError("read failed")
    ipc_error = ValueError("malformed reply")
    turns = []

    def read(*_):
        loop.call_soon_threadsafe(reading.set)
        try:
            assert release.wait(3)
            if failure == "read":
                raise read_error
            return {}, False
        finally:
            read_done.set()

    async def turn_state(_):
        turns.append(asyncio.current_task())
        try:
            await reading.wait()
            if failure == "ipc":
                raise ipc_error
            if failure == "read":
                release.set()
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)  # retirement can itself suspend
            ipc_done.set()

    monkeypatch.setattr(ui_server, "_bootstrap_session", lambda *_: {})
    monkeypatch.setattr(ui_server, "_read_session_bootstrap", read)
    monkeypatch.setattr(internal_client, "turn_state", turn_state)
    with ui_server.app.test_request_context("/api/sessions/example/bootstrap"):
        request = asyncio.create_task(ui_server.sessions_bootstrap("example"))
        try:
            await asyncio.wait_for(reading.wait(), 3)
            if failure == "cancel":
                request.cancel()
            if failure != "read":
                await asyncio.wait_for(ipc_done.wait(), 3)
                # The worker is still blocked. A second disconnect must not detach it.
                if failure == "cancel":
                    request.cancel()
                done, _ = await asyncio.wait({request}, timeout=0.05)
                assert not done
                release.set()
            error = read_error if failure == "read" else ipc_error
            with pytest.raises(asyncio.CancelledError if failure == "cancel" else type(error)) as caught:
                await asyncio.wait_for(request, 3)
            if failure != "cancel":
                assert caught.value is error
            assert read_done.is_set() and ipc_done.is_set() and turns[0].done()
        finally:
            release.set()
            for task in [request, *turns]:
                task.cancel()
            await asyncio.gather(request, *turns, return_exceptions=True)


def test_shared_bot_bootstrap_uses_worker_classification(installed_state, monkeypatch):
    original = ui_server._is_bot_session
    on_loop = []

    def check(sid):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return original(sid)
        on_loop.append(sid)
        return True

    monkeypatch.setattr(ui_server, "_is_bot_session", check)
    monkeypatch.setattr(internal_client, "turn_state", AsyncMock(return_value={"body": {
        "foreground": "running", "connection": "connected", "pending_activity_output_count": 2,
        "background_activities": [{"item_kind": "backend_activity"}],
    }}))
    response = call(signed_client(installed_state, "member"), "GET", "/api/sessions/ses_visible/bootstrap")
    assert response.status_code == 200
    assert response.get_json()["turn_state"] == {
        "foreground": "running", "connection": "connected", "in_flight": True, "native_turn_started": False,
        "pending_input_count": 0, "pending_activity_output_count": 0, "background_activities": [],
    }
    assert not on_loop


def test_bootstrap_config_detaches_before_role_filter_and_tracks_hostname(monkeypatch, tmp_path):
    from vibe.authorization import AuthorizationContext
    from vibe import api

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config()
    owner, member, viewer = [AuthorizationContext(instance_role=role) for role in ("owner", "member", "viewer")]
    monkeypatch.setattr(api.socket, "gethostname", lambda: "first")
    expected = [ui_server._config_payload_for_context(V2Config.load(), role) for role in (owner, member, viewer)]
    copies = []
    original = copy.deepcopy

    def observe(value, *args, **kwargs):
        if isinstance(value, V2Config):
            copies.append(True)
        return original(value, *args, **kwargs)

    monkeypatch.setattr(copy, "deepcopy", observe)
    first = ui_server._bootstrap_config(owner)
    assert first == expected[0]
    first["ui"].clear()
    copies.clear()
    for role, payload in zip((member, viewer, owner), (expected[1], expected[2], expected[0])):
        assert ui_server._bootstrap_config(role) == payload
    assert not copies
    monkeypatch.setattr(api.socket, "gethostname", lambda: "second")
    assert ui_server._bootstrap_config(owner)["ui"]["system_hostname"] == "second"
    config.ui.instance_name = "updated"
    config.save()
    assert ui_server._bootstrap_config(viewer)["ui"]["instance_name"] == "updated"


def test_bootstrap_reuses_only_unchanged_agent_repair(monkeypatch, tmp_path):
    calls = []
    original = VibeAgentStore.ensure_builtin_default_agents

    def record(self, backends):
        calls.append(self.db_path)
        return original(self, backends)

    monkeypatch.setattr(VibeAgentStore, "ensure_builtin_default_agents", record)
    client = ui_server.app.test_client()

    def bootstrap():
        response = client.get(f"/api/sessions/{session}/bootstrap", base_url="http://localhost")
        assert response.status_code == 200
        payload = response.get_json()
        assert payload["agents"] and payload["config"]
        return {row["name"]: row for row in payload["agents"]}

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    session = ids["session_a"]
    bootstrap()  # initial writes must not certify an unverified generation
    bootstrap()
    queries = []
    engine = get_cached_sqlite_engine()

    def collect(_conn, _cursor, statement, *_):
        queries.append(statement)

    checkouts = []

    def checkout(*_):
        checkouts.append(True)

    event.listen(engine, "before_cursor_execute", collect)
    event.listen(engine, "checkout", checkout)
    try:
        calls.clear()
        bootstrap()
        warm = len(queries)
        assert not calls
        # Access gate, Chat read, repair receipt and catalog plus request hooks.
        assert 0 < len(checkouts) <= 5
        config.agents.codex.enabled = not config.agents.codex.enabled
        config.save()
        queries.clear()
        assert bootstrap()["codex"]["enabled"] is config.agents.codex.enabled
        assert len(queries) > warm and calls == [paths.get_sqlite_state_path()]
    finally:
        event.remove(engine, "before_cursor_execute", collect)
        event.remove(engine, "checkout", checkout)

    bootstrap()
    calls.clear()
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as other, other:
        assert other.execute("DELETE FROM agents WHERE name = 'vibey'").rowcount == 1
    assert "vibey" in bootstrap() and calls == [paths.get_sqlite_state_path()]
    bootstrap()
    calls.clear()
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agents SET enabled = 0 WHERE name = 'main'")
    bootstrap()
    assert calls == [paths.get_sqlite_state_path()]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT enabled FROM agents WHERE name = 'main'").scalar_one() == 1

    second = tmp_path / "another"
    monkeypatch.setenv("AVIBE_HOME", str(second))
    _, ids = _setup_state(second)
    session = ids["session_a"]
    assert "vibey" in bootstrap() and calls[-1] == paths.get_sqlite_state_path()


@pytest.mark.asyncio
@pytest.mark.parametrize("route, code", [("quota", "quota_auto_continue_disabled"), ("queue", "not_found")])
async def test_session_denial_allows_loop_tick_during_sqlite_read(monkeypatch, route, code):
    loop = asyncio.get_running_loop()
    tick = threading.Event()
    observed = []

    def blocked(*_):
        loop.call_soon_threadsafe(tick.set)
        observed.append(tick.wait(timeout=2))
        return route == "queue"

    monkeypatch.setattr(state_switches, "quota_auto_continue_enabled", blocked)
    monkeypatch.setattr(agent_session_rows, "is_bot_session", blocked)
    monkeypatch.setattr(internal_client, "send_now", AsyncMock())
    monkeypatch.setattr(internal_client, "cancel_quota_continuation", AsyncMock())
    with ui_server.app.test_request_context("/api/sessions/example", method="POST"):
        ui_server.g.authorization_context = SimpleNamespace(is_instance_owner=False)
        handler = ui_server.sessions_cancel_quota_continuation if route == "quota" else ui_server.sessions_queue_send_now
        response, status = await handler("ses_main", "missing")
    assert observed == [True]
    assert status == 404 and response.body == ui_server.jsonify({"ok": False, "code": code}).body
    internal_client.send_now.assert_not_awaited()
    internal_client.cancel_quota_continuation.assert_not_awaited()
